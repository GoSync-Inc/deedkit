from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


# spec: ANYM-626
def test_parallel_development_names_bb_as_the_orchestration_host_and_maps_every_paradev_command():
    text = (ROOT / "docs/operations/parallel-development.md").read_text()
    section = text.split("## Orchestration host\n", 1)[1].split("\n## ", 1)[0]
    for instruction in (
        "bb thread spawn", "--parent-self", "--visibility visible", "--new-environment worktree",
        "bb thread list", "--parent-thread", "bb thread log", "bb thread output", "bb thread tell",
        "BB_WORKER_", "bb thread archive", "bb thread stop", "bb automation create",
        "(feedback-autoloop.md)",
    ):
        assert instruction in section, instruction
