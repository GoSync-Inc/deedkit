"""Session cutover preflight, connection evidence and recovery (ANYM-896, ANYM-937)."""
from contextlib import suppress
from datetime import timedelta
import json
import os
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
            if project["services"][holder] not in p.HOLDER_TARGETS:
                continue
            if holder in fresh:
                if project["services"][holder] == "telegram-holder":
                    if not {holder, pair["collector"]}.issubset(settings.get("call_signaling", [])):
                        raise p.Refused("call_signaling must include both the Telegram collector and holder")
                    p.admission.voice_paths(settings, required=True)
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


def telegram_data_option(argv, option, value):
    """Only the packaged Telegram owner may receive these data paths via its command."""
    if argv[:3] != ["python", "-m", "telegram_session_holder"]:
        return False
    if option == "--session":
        path = Path(value)
        return (path.is_relative_to("/sessions") and ".." not in path.parts
                and path.suffix == ".session" and str(path) == value)
    return value == {"--socket-directory": p.HOLDER_SOCKETS, "--lock-directory": p.SESSION_LOCKS,
                     "--credentials-file": "/run/secrets/telegram_credentials",
                     "--permit-file": "/run/secrets/telegram_permit",
                     "--database-url-file": "/run/secrets/holder_dsn"}.get(option)


def check_telegram_child(mounts, owner, reader, command):
    """Bind the new owner and rollback to the previous child, without opening its SQLite file."""
    try:
        config = "/run/secrets/telegram_config"
        old, new = p.read(mounts[config]), p.read(reader[config])
        relative = Path(old["session_file"]).relative_to("/sessions")
        session = Path(mounts["/sessions"]) / relative
        credentials, permit = old["credentials_file"], old["permit_file"]
        transferred = {"/sessions", p.SESSION_LOCKS, credentials}
        retained = set(mounts) - transferred - {config}
        if (any(reader.get(k) != mounts[k] for k in retained)
                or ("/run/secrets/holder_dsn" in owner and owner["/run/secrets/holder_dsn"] in reader.values())
                or ".." in relative.parts or not relative.name.endswith(".session")
                or session.resolve(strict=True) != session or not stat.S_ISREG(session.stat().st_mode)
                or new["account"] != old["account"] or new["session_holder"] is not True
                or new["holder_socket_directory"] != p.HOLDER_SOCKETS or new["permit_file"] != permit
                or reader[permit] != mounts[permit] or reader[p.HOLDER_SOCKETS] != owner[p.HOLDER_SOCKETS]
                or any(mounts[k] != owner[k] for k in ("/sessions", p.SESSION_LOCKS, credentials, permit))
                or {"/sessions", p.SESSION_LOCKS, credentials, "/run/secrets/holder_dsn"}.intersection(reader)
                or {mounts["/sessions"], mounts[credentials], mounts[p.SESSION_LOCKS]}.intersection(reader.values())):
            raise ValueError
        required = {"--session": old["session_file"], "--account": old["account"],
                    "--credentials-file": credentials, "--permit-file": permit,
                    "--socket-directory": p.HOLDER_SOCKETS, "--lock-directory": p.SESSION_LOCKS,
                    "--database-url-file": "/run/secrets/holder_dsn"}
        if command[:3] != ["python", "-m", "telegram_session_holder"]:
            raise ValueError
        flags = {"--mutations", "--capture-updates"}
        args = iter(command[3:])
        for option in args:
            if option in flags:
                flags.remove(option)
            elif required.pop(option) != next(args, None):
                raise ValueError
        if required or flags:
            raise ValueError
        try:
            (session.parent / ".holder-terminal").lstat()
        except FileNotFoundError:
            return
    except (TypeError, ValueError, KeyError, OSError, RuntimeError):
        raise p.Refused("cannot verify the previous Telegram session and ownership") from None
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
    if project["services"][holder] == "telegram-holder":
        p.check_telegram_child(mounts, owner, reader, documents[name]["services"][holder].get("command"))
    else:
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
    if project["services"][holder] == "telegram-holder":
        # The same guarded step covers the in-place return. Never sleep on call admission.
        if not any(row["held"] and row.get("owner_pid") == os.getpid()
                   for row in p.admission.status(settings)) or p.active_calls(settings):
            raise p.Refused("admission_unverified: cannot restore the Telegram child")
    else:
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
    undo = ("inspect the pair under the pause (production.md, Telegram first cutover and return)"
            if any(project["services"][h] == "telegram-holder" for h in fresh) else
            "undo it by hand (docs/whatsapp-native.md, Session holder cutover, Undo of one account)")
    try:
        lost = [(collector, p.holder_child(project, item, collector)) for collector in children]
    except Exception as exc:
        lost = [(", ".join(children), f"it could not be read ({type(exc).__name__})")]
    lost = [f"{project['name']}/{collector}: {why}" for collector, why in lost if why]
    rebuild = (bool(lost) and len(pairs) == len(fresh) == 1 and (release.parent / "current.json").exists()
               and project["services"][fresh[0]] in p.HOLDER_TARGETS)
    if lost and not rebuild:
        raise p.Refused(f"{code}{failure}; the first cutover cannot go back to child mode ({'; '.join(lost)}); nothing more "
                      f"was stopped or started: {undo}")
    try:
        if rebuild:
            p.restore_replaced_child(settings, documents, project, item, release, fresh[0], receipt, before, up)
        else:
            p.run(before + ["stop", *later, *pairs])
            for holder in fresh:
                if project["services"][holder] in p.HOLDER_TARGETS and (release.parent / "current.json").exists():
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


def retained_holders(project, services):
    """Only the reader is replaced. The running provider client must accept the new reader."""
    return [name for name, pair in (project.get("sessions") or {}).items()
            if name not in services and pair["collector"] in services]


def holder_collectors(project, services):
    """The collectors in `services` whose holders are there too: they start after their holders and stop first."""
    return [mark["collector"] for holder, mark in (project.get("sessions") or {}).items()
            if holder in services and mark["collector"] in services]


def holder_since():
    return (p.holder_clock() - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def holder_log(container, since):
    """The holder's log lines since `since` (its JSON events go to stderr). Only event types and numeric generations
    contribute to release evidence. Do not retain log lines."""
    try:
        result = p.subprocess.run(["docker", "logs", "--since", since, container], capture_output=True, text=True,
                                timeout=30)
    except (p.subprocess.TimeoutExpired, OSError):  # a failed read is no attach seen; the deadline decides
        return []
    return (result.stdout + result.stderr).splitlines() if result.returncode == 0 else []


def holder_attached(command, project, holders, since, *, fresh=(), observations=None):
    """First attachment requires both provider connection and collector readiness, in either order."""
    def seen(container, holder, first):
        attached = connected_seen = False
        connected = not first  # The retained owner can have connected long before this release.
        generation = None
        for line in p.holder_log(container, since):
            with suppress(ValueError, RecursionError):
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                name = event.get("event")
                if name in ("holder.attached", "holder.provider_connected"):
                    number = event.get("generation")
                    if type(number) is int and number > 0:
                        generation = number
                    if name == "holder.attached":
                        # WhatsApp accepts a reader before its first provider start (generation zero).
                        attached = True
                        if "generation" in event and (type(number) is not int or number <= 0):
                            connected = False
                            generation = None
                    else:
                        connected = type(number) is int and number > 0
                        connected_seen = connected_seen or connected
                elif name == "holder.detached":
                    attached = False
                elif name == "holder.provider_disconnected":
                    connected = False
                elif name == "holder.session_terminal":
                    prefix = "first_cutover_unrestored: " if first else ""
                    raise p.TerminalSession(prefix + "terminal session requires operator recovery")
                elif name == "holder.claimed":
                    attached = connected = False
                    generation = None
        if attached and connected and observations is not None:
            observations[holder] = {"generation": generation, "provider_connected_seen": connected_seen}
        return attached and connected
    deadline = p.time.monotonic() + p.HOLDER_ATTACH_S
    containers = {h: p.run(command + ["ps", "-q", h]).split() for h in holders}
    # Recheck the whole group on each poll: the first reader can detach while the second starts.
    while True:
        ready = True
        for holder, ids in containers.items():
            first = holder in fresh and project["services"][holder] in p.HOLDER_TARGETS
            if len(ids) != 1 or not seen(ids[0], holder, first):
                if len(ids) != 1 or p.time.monotonic() >= deadline:
                    reason = "no connected provider and collector" if first else "no collector attached"
                    return f"{reason} to {project['name']}/{holder} within {p.HOLDER_ATTACH_S} s"
                ready = False
        if ready:
            return None
        p.time.sleep(p.HOLDER_ATTACH_POLL)


def rollback_settle(settings, sha):
    """Close a rollback that restored the previous images but ran out of its attach wait: the same checks again,
    read-only, then the missing rollback.json. No container is touched and no earlier receipt is rewritten."""
    p.admission.ensure_open(settings)
    state = Path(settings["state_directory"])
    release = state / sha
    if not (release / "rollback-attempted.json").exists() or (release / "rollback.json").exists():
        raise p.Refused("this release has no unfinished rollback")
    if p.unfinished(state) != [sha]:
        raise p.Refused("another apply or rollback is unfinished: " + ", ".join(p.unfinished(state)))
    result, prepared = p.read(release / "result.json"), p.read(release / "prepared.json")
    if result.get("status") != "unhealthy" or result.get("sha") != sha:
        raise p.Refused("only the rollback of a release that failed its health wait is settled")
    if (prepared["config_digest"] != p.settings_digest(settings)
            or prepared.get("current_digest") != p.digest(p.read(state / "current.json"))):
        raise p.Refused("the configuration or the current release changed since this release was prepared")
    projects = {project["name"]: project for project in settings["projects"]}
    since, images, kept_images = p.read(release / "rollback-attempted.json")["started_at"], {}, {}
    for item in result["rollback"]["projects"]:
        project, name, kept = projects[item["name"]], item["name"], item.get("kept") or {}
        path = release / (name + ".before.json")
        if item["services"] != sorted(project["services"]) or p.digest(p.read(path)) != item["before_file_digest"]:
            raise p.Refused("the before-release snapshot or the selected services changed")
        before = p.read(path)["services"]
        command = ["docker", "compose", "--profile", "*", "--project-name", name, "-f", str(path)]
        for service in item["services"]:
            ids = p.run(command + ["ps", "-q", service]).split()
            actual = json.loads(p.run(["docker", "inspect", ids[0]]))[0] if len(ids) == 1 else {}
            # A kept container stays the same one; every other one was replaced by the rollback.
            same = str(actual.get("Id")).startswith(item["running"][service]["container"])  # recorded as a short ID
            if actual.get("Image") != before[service]["image"] or not p.steady(actual) or same != (service in kept):
                raise p.Refused(f"{name}/{service} does not run steadily on its image from before the release")
        images[name] = {service: before[service]["image"] for service in item["services"] if service not in kept}
        if kept:
            kept_images[name] = {service: item["running"][service]["image"] for service in kept}
        if failure := p.holder_attached(command, project, p.retained_holders(project, list(images[name])), since):
            raise p.Refused(failure)
    outcome = {"sha": sha, "status": "rolled-back", "rolled_back_at": p.now(), "previous_images": images,
               "settled": "every check of the rollback passed after its attach wait ran out",
               **({"kept_images": kept_images} if kept_images else {})}
    p.write(release / "rollback.json", outcome)
    return outcome
