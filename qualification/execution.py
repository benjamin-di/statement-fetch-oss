"""Exercise a trusted upstream checkout offline. Never use a personal configuration."""

import importlib
import json
import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path
from types import SimpleNamespace


def exercise(upstream, slug, module, *args):
    sys.path[:0] = [str(Path(upstream) / "apps" / slug), str(Path(upstream) / "core")]
    m = importlib.import_module(module)
    app = m.App.__new__(m.App)
    app.args = m.build_parser().parse_args(args)
    app.config = m.load_config(Path(app.args.config))
    app.stats = {}
    online = getattr(m, "ONLINE", "")
    app.discovery = SimpleNamespace(
        data={
            str(i): dict(
                category="Statement",
                date="2026-05-01",
                title=str(i),
                order_number=str(i),
                purchase_type=online,
                purchase_date="2026-05-01",
            )
            for i in range(12)
        }
    )

    def offline(*a, **kw):
        return False

    app.cmd_discover = app._pilot_report = app._stop_if_cut_short = offline
    app._hold_while_the_day_is_spent = app._already_done = offline
    m.listing.before_resume = m.listing.after_resume = m.listing.read_again_first = (
        offline
    )
    counts = []
    app.process = app.process_purchases = lambda rows, **kw: counts.append(len(rows))
    if app.args.pilot:
        app.cmd_pilot()
    elif app.args.resume:
        app.cmd_resume()
    elif app.args.all and app.args.yes:
        if slug == "amazon":
            app.cmd_run([online], "all")
        else:
            app.cmd_run("all")
    print(json.dumps(counts))


def qualify(upstream):
    from statement_fetch.archives.models import ArchiveSource
    from statement_fetch.paperpull.launch import CATALOG, QUALIFIED, prepare_launch

    evidence = {}
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        (home / "VERSION").write_bytes((upstream / "VERSION").read_bytes())
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(
            home / "gui" / ".venv"
        )
        for slug in sorted(QUALIFIED):
            output = home / slug
            output.mkdir()
            app = home / "apps" / slug
            app.mkdir(parents=True)
            script = slug + ("_receipts.py" if slug == "amazon" else "_docs.py")
            (app / script).touch()
            source = ArchiveSource(
                slug, slug, "primary", output / CATALOG[slug].filename, (output,)
            )
            (app / "config.json").write_text(json.dumps(dict(output_dir=str(output))))
            evidence[slug] = {}
            for mode in ("pilot", "resume", "all"):
                for budget in [None] if mode == "all" else [None, 1, 2, 3, 4, 5]:
                    plan = prepare_launch(source, home, mode, budget)
                    snapshot = home / "snapshot.json"
                    snapshot.write_bytes(plan.config)
                    result = subprocess.check_output(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(Path(__file__).resolve()),
                            "exercise",
                            str(upstream),
                            slug,
                            Path(script).stem,
                            *plan.argv[6:-1],
                            str(snapshot),
                        ],
                        cwd=app,
                        timeout=30,
                        text=True,
                    )
                    counts = json.loads(result.splitlines()[-1])
                    if counts != [12 if mode == "all" else budget or 5]:
                        raise ValueError((slug, mode, budget, counts))
                    evidence[slug][f"{mode}-{budget or 'default'}"] = counts[0]
    return evidence


if __name__ == "__main__":
    if sys.argv[1] == "exercise":
        exercise(*sys.argv[2:])
    else:
        print(json.dumps(qualify(Path(sys.argv[1]).resolve()), sort_keys=True))
