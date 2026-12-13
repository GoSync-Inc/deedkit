"""Session cutover preflight, connection evidence and recovery (ANYM-896, ANYM-937)."""
from contextlib import suppress
import json
from pathlib import Path
import stat

p = globals().get("p")
if p is None:
    raise ImportError("release_sessions.py is loaded by production.py (tool_module)")


def check_cutover_inputs(settings, receipt, documents, state, release):
    for project, item in zip(settings["projects"], receipt["projects"], strict=True):
        p.check_inputs(project, item, documents[project["name"]])
        pairs = project.get("sessions") or {}
        if not pairs or not (state / "current.json").exists():
            continue
        recorded = p.recorded_inputs(state, project["name"])
        fresh = p.holder_fresh(item, pairs)
        for holder, pair in pairs.items():
            if project["services"][holder] != "whatsapp-holder":
                continue
            if holder in fresh:
                p.prior_child(project, item, release, holder, receipt, documents)
            elif pair["collector"] in recorded and holder not in recorded:
                # A failed first cutover can leave an exited holder beside a restored child.
                # Its mere presence is not evidence of a previously connected pair.
                raise p.Refused("unconfirmed first cutover: restore the child configuration, remove the stopped "
                                "holder and verify the applied child baseline before create-holder")


def holder_fresh(item, holders):
    """The holders among `holders` a release starts for the first time: prepare found the container `create-holder`
    created and nothing ever started (condition `created`), so there is no previous holder to go back to."""
    return [holder for holder in holders if ((item.get("session") or {}).get(holder) or {}).get("precedence") == "created"]


def holder_child(project, item, collector):
    """Why a first cutover's collector cannot go back on its container from before the release, or None: that container
    is gone (Compose replaced it with the attach-mode one), no longer has the recorded image and settings, or is not
    the service's only container. Never started on a doubt."""
    identity = item["running"][collector]
    try:
        actual = json.loads(p.run(["docker", "inspect", identity["container"]]))[0]
    except Exception:
        return "its container from before the release is gone (the attach-mode collector replaced it)"
    if actual.get("Image") != identity["image"] or p.container_settings(actual) != identity["settings"]:
        return "its container from before the release no longer has the recorded image and settings"
    ids = p.run(["docker", "ps", "--all", "--filter", "label=com.docker.compose.oneoff=False",
               "--filter", "label=com.docker.compose.project=" + project["name"],
               "--filter", "label=com.docker.compose.service=" + collector, "--format", "{{.ID}}"]).split()
    if [other for other in ids if not (other.startswith(identity["container"]) or identity["container"].startswith(other))]:
        return "another container of the service exists beside its container from before the release"
    return None


def check_child_session(mounts, owner, reader):
    """The WhatsApp terminal marker lives in the configured session directory inside /sessions."""
    try:
        config = "/run/secrets/whatsapp_config"
        if reader[config] != owner[config]:
            raise ValueError
        old, new = (p.read(unit[config]) for unit in (mounts, owner))
        relative = Path(old["session_directory"]).relative_to("/sessions")
        directory = Path(mounts["/sessions"]) / relative
        if (new["session_directory"] != old["session_directory"] or old["account"] != new["account"]
                or ".." in relative.parts or directory.resolve(strict=True) != directory
                or not stat.S_ISDIR(directory.stat().st_mode)):
            raise ValueError
        try:
            (directory / ".holder-terminal").lstat()
        except FileNotFoundError:
            return
    except (TypeError, ValueError, KeyError, OSError, RuntimeError):
        raise p.Refused("cannot verify the previous WhatsApp session directory") from None
    raise p.Refused("terminal session requires operator recovery")


def prior_child(project, item, release, holder, receipt, documents):
    """Return the exact applied child Compose command or refuse. The cutover's own before-file already has
    the new mounts. Only the preceding applied release can supply the original session and child configuration."""
    name = project["name"]
    collector = project["sessions"][holder]["collector"]
    state = release.parent
    current = p.read(state / "current.json")
    recorded = p.recorded_inputs(state, name, current).get(collector)
    identity = item["running"][collector]
    if (receipt.get("current_digest") != p.digest(current) or not recorded or not recorded.get("digest")
            or any(recorded.get(key) != value for key, value in identity.items())):
        raise p.Refused("previous child identity is not bound to this cutover")
    previous = state / current["sha"]
    prepared = p.read(previous / "prepared.json")
    old = next(entry for entry in prepared["projects"] if entry["name"] == name)
    path = previous / (name + ".json")
    if prepared["sha"] != current["sha"] or old["file"] != str(path) or p.digest(p.read(path)) != old["digest"]:
        raise p.Refused("previous child Compose snapshot changed")
    p.check_env_files({"services": [collector]}, old, prepared)
    command = ["docker", "compose", "--profile", "*", "--project-name", name, "-f", str(path)]
    document = json.loads(p.run(command + ["config", "--format", "json"]))
    child = document["services"][collector]
    p.validate_runtime(child)
    mounts = {target: source for source, target in p.binds(child)}
    owner = {target: source for source, target in p.binds(documents[name]["services"][holder])}
    if (not mounts.get("/sessions", "").endswith("-session") or p.HOLDER_SOCKETS in mounts
            or not mounts.get(p.SESSION_LOCKS) or any(mounts[k] != owner.get(k) for k in ("/sessions", p.SESSION_LOCKS))
            or child["image"] != identity["image"] or child["labels"].get(p.INPUT_LABEL) != recorded["digest"]
            or p.digest(p.service_definition(child)) != recorded["parts"]["compose"]):
        raise p.Refused("previous child does not match its image, inputs or session")
    p.check_inputs(project, {"inputs": {collector: recorded}}, document)
    reader = {target: source for source, target in p.binds(documents[name]["services"][collector])}
    p.check_child_session(mounts, owner, reader)
    if json.loads(p.run(["docker", "image", "inspect", identity["image"]]))[0]["Id"] != identity["image"]:
        raise p.Refused("previous child image missing")
    return command, child


def restore_replaced_child(settings, documents, project, item, release, holder, receipt, before, up):
    """One fresh pair only. Do not use this path to compensate for drift on a retained child."""
    collector = project["sessions"][holder]["collector"]
    inspections = {}
    document, actual = p.snapshot(project, stopped=True, exited={holder}, inspections=inspections)
    if (p.digest(document) != item["before_digest"]
            or actual[collector]["container"] == item["running"][collector]["container"]
            or any(actual[s]["image"] != receipt["images"][project["services"][s]]
                   or inspections[s]["Config"]["Labels"].get(p.REVISION_LABEL) != receipt["sha"]
                   for s in (holder, collector))):
        raise p.Refused("the attempted pair cannot be identified")
    p.prior_child(project, item, release, holder, receipt, documents)
    p.wait_for_calls(settings, p.time.monotonic() + p.CALL_WAIT)
    p.run(before + ["stop", collector, holder])
    for service in (collector, holder):
        stopped = json.loads(p.run(["docker", "inspect", actual[service]["container"]]))[0]
        if stopped["State"]["Status"] != "exited":
            raise p.Refused("the attempted pair has not stopped")
    command, child = p.prior_child(project, item, release, holder, receipt, documents)
    p.check_session_openers(settings, documents, [(project, collector, child)])
    p.run(command + up + [collector])
    p.holder_steady(command, project, item["running"], {collector: item["running"][collector]["image"]})


def holder_restore(settings, documents, project, item, release, pairs, later, failure, receipt):
    """In apply, criterion 7: the pairs of a failed project back on their previous images (the release's before-file),
    holders first, then kept, so the release's rollback leaves them as they are. A failed restore leaves the attempt
    unresolved. A first cutover's pair (holder_fresh) has no previous holder: the holder stays stopped and its collector
    starts again on its own checked child-mode container. If Compose replaced that container, a single fresh WhatsApp
    pair may return to the bound child snapshot. Without a verified return path, leave the attempt unresolved."""
    before = ["docker", "compose", "--profile", "*", "--project-name", project["name"], "-f",
              str(release / (project["name"] + ".before.json"))]
    up = ["up", "-d", "--no-build", "--pull", "never", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "180"]
    fresh = p.holder_fresh(item, pairs)
    children = [project["sessions"][holder]["collector"] for holder in fresh]
    code = "first_cutover_unrestored: " if fresh else ""
    undo = "undo it by hand (docs/whatsapp-native.md, Session holder cutover, Undo of one account)"
    try:
        lost = [(collector, p.holder_child(project, item, collector)) for collector in children]
    except Exception as exc:
        lost = [(", ".join(children), f"it could not be read ({type(exc).__name__})")]
    lost = [f"{project['name']}/{collector}: {why}" for collector, why in lost if why]
    rebuild = (bool(lost) and len(pairs) == len(fresh) == 1 and (release.parent / "current.json").exists()
               and project["services"][fresh[0]] == "whatsapp-holder")
    if lost and not rebuild:
        raise p.Refused(f"{code}{failure}; the first cutover cannot go back to child mode ({'; '.join(lost)}); nothing more "
                      f"was stopped or started: {undo}")
    try:
        if rebuild:
            p.restore_replaced_child(settings, documents, project, item, release, fresh[0], receipt, before, up)
        else:
            p.run(before + ["stop", *later, *pairs])
            for holder in fresh:
                if project["services"][holder] == "whatsapp-holder" and (release.parent / "current.json").exists():
                    p.prior_child(project, item, release, holder, receipt, documents)
        for members in ([holder for holder in pairs if holder not in fresh], [service for service in later
                                                                              if service not in children]):
            if members:
                p.run(before + up + members)
                p.holder_steady(before, project, item["running"], {service: item["running"][service]["image"]
                                                                 for service in members})
        for collector in children if not rebuild else ():  # restart only the verified original container
            identity = item["running"][collector]
            if why := p.holder_child(project, item, collector):
                raise p.Refused(f"{project['name']}/{collector}: {why}")
            p.run(["docker", "start", identity["container"]])
            actual = json.loads(p.run(["docker", "inspect", identity["container"]]))[0]
            if actual.get("Image") != identity["image"] or not p.steady(actual):
                raise p.Refused(f"{project['name']}/{collector} is not running steadily on its container from before the release")
            if settle := p.restart_loop(project, item, [(collector, identity["container"], actual)]):
                raise p.Refused(settle)
        for service in (*pairs, *later):
            image = item["running"][service]["image"]
            labels = (json.loads(p.run(["docker", "image", "inspect", image]))[0].get("Config") or {}).get("Labels") or {}
            item.setdefault("kept", {})[service] = {"container": item["running"][service]["container"], "image": image,
                                                    "revision": labels.get(p.REVISION_LABEL)}
    except Exception as exc:
        raise p.Refused(f"{code}{failure}; restoring the previous {project['name']} pair failed too "
                      f"({exc if isinstance(exc, p.Refused) else type(exc).__name__}); inspect it before any recovery"
                      + (f", then {undo}" if fresh else "")) from exc


def holder_attached(command, project, holders, since, *, fresh=()):
    """A first WhatsApp attachment authenticates the socket before starting the provider. Wait for both."""
    def seen(container, first):
        attached = connected = False
        for line in p.holder_log(container, since):
            with suppress(ValueError, RecursionError):
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                name = event.get("event")
                if not first:
                    if name == "holder.attached":
                        return True
                    continue
                if name == "holder.attached":
                    attached = True
                elif name == "holder.provider_connected":
                    connected = type(event.get("generation")) is int and event["generation"] > 0
                elif name == "holder.detached":
                    attached = False
                elif name == "holder.provider_disconnected":
                    connected = False
                elif name == "holder.session_terminal":
                    raise p.TerminalSession("first_cutover_unrestored: terminal session requires operator recovery")
                elif name == "holder.claimed":
                    attached = connected = False
        return attached and connected
    deadline = p.time.monotonic() + p.HOLDER_ATTACH_S
    for holder in holders:
        ids = p.run(command + ["ps", "-q", holder]).split()
        first = holder in fresh and project["services"][holder] == "whatsapp-holder"
        while not (len(ids) == 1 and seen(ids[0], first)):
            if len(ids) != 1 or p.time.monotonic() >= deadline:
                reason = "no connected provider and collector" if first else "no collector attached"
                return f"{reason} to the recreated {project['name']}/{holder} within {p.HOLDER_ATTACH_S} s"
            p.time.sleep(p.HOLDER_ATTACH_POLL)
    return None
