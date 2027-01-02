import pytest

from hadeploy import cli, manifest, registry

GOOD = '''
schema = 1
service_user = "sample"
services = ["sample"]
apk_packages = ["python3"]
data_dirs = ["/var/lib/sample"]
build = ["sh", "deploy/build.sh"]
[init_scripts]
sample = "deploy/sample.initd"
'''


def _change(change: str, base: str = GOOD) -> str:
    """Replace the top-level line that sets the same key, or append the line when the key is new."""
    key = change.split("=", 1)[0].strip()
    lines, done = [], False
    for line in base.splitlines():
        if line.startswith(f"{key} =") and not done:
            lines.append(change)
            done = True
        else:
            lines.append(line)
    if not done:
        # top-level keys must come before the first table
        idx = next((i for i, l in enumerate(lines) if l.startswith("[")), len(lines))
        lines.insert(idx, change)
    return "\n".join(lines)


def test_parse_minimal_fills_defaults():
    m = manifest.parse(GOOD)
    assert m.services == ("sample",) and m.health_timeout_s == 60
    assert m.migrate == () and m.cron == () and m.ignore_paths == ()
    assert m.service_user == "sample" and m.init_scripts == {"sample": "deploy/sample.initd"}
    assert m.apk_packages == ("python3",) and m.data_dirs == ("/var/lib/sample",)
    assert m.snapshot_exclude == () and m.build == ("sh", "deploy/build.sh")
    assert manifest.MANIFEST_PATH == "deploy/app.toml"


def test_parse_full():
    text = _change('migrate = ["python3", "-m", "app.migrate"]', GOOD)
    text = _change('health_timeout_s = 120', text)
    text = _change('snapshot_exclude = ["/var/lib/sample/cache"]', text)
    text = _change('ignore_paths = ["docs", "README.md"]', text)
    text += '\n[[cron]]\nname = "backup"\nperiod = "daily"\nscript = "deploy/backup.sh"\n'
    m = manifest.parse(text)
    assert m.migrate == ("python3", "-m", "app.migrate") and m.health_timeout_s == 120
    assert m.snapshot_exclude == ("/var/lib/sample/cache",) and m.ignore_paths == ("docs", "README.md")
    assert m.cron == (manifest.CronJob(name="backup", period="daily", script="deploy/backup.sh"),)


@pytest.mark.parametrize("change, msg", [
    ('schema = 2', "schema"),
    ('service_user = "root"', "service_user"),
    ('service_user = "deploy"', "service_user"),
    ('service_user = "deploy-build"', "service_user"),
    ('service_user = "deploy-fetch"', "service_user"),
    ('service_user = "deploy-build-other"', "service_user"),
    ('service_user = "Bad User"', "service_user"),
    ('services = ["../x"]', "service"),
    ('services = []', "service"),
    ('apk_packages = ["py3; rm -rf /"]', "apk_packages"),
    ('data_dirs = ["var/lib/x"]', "absolute"),
    ('data_dirs = ["/var/lib/x/../y"]', "normalised"),
    ('data_dirs = ["/var/lib/x/"]', "normalised"),
    ('build = "make"', "build"),
    ('build = []', "build"),
    ('build = ["sh", ""]', "build"),
    ('build = ["sh", 1]', "build"),
    ('migrate = "x"', "migrate"),
    ('health_timeout_s = 0', "health_timeout_s"),
    ('health_timeout_s = 4', "health_timeout_s"),
    ('health_timeout_s = 601', "health_timeout_s"),
    ('health_timeout_s = "60"', "health_timeout_s"),
    ('health_timeout_s = true', "health_timeout_s"),
    ('snapshot_exclude = ["/var/lib/elsewhere/x"]', "snapshot_exclude"),
    ('snapshot_exclude = ["/var/lib/sampler/x"]', "snapshot_exclude"),
    ('ignore_paths = ["/etc"]', "ignore_paths"),
    ('ignore_paths = ["../x"]', "ignore_paths"),
    ('surprise = 1', "unknown key"),
])
def test_parse_rejects(change, msg):
    with pytest.raises(manifest.ManifestError, match=msg):
        manifest.parse(_change(change))


def test_schema_is_required():
    with pytest.raises(manifest.ManifestError, match="schema"):
        manifest.parse(GOOD.replace("schema = 1\n", ""))


@pytest.mark.parametrize("key", ["service_user", "services", "data_dirs", "build", "init_scripts"])
def test_required_keys(key):
    lines = []
    skip_table = False
    for line in GOOD.splitlines():
        if key == "init_scripts" and line.startswith("[init_scripts]"):
            skip_table = True
            continue
        if skip_table and line.startswith("sample ="):
            continue
        if not line.startswith(f"{key} ="):
            lines.append(line)
    with pytest.raises(manifest.ManifestError):
        manifest.parse("\n".join(lines))


def test_init_script_for_every_service_and_no_extras():
    two = _change('services = ["sample", "extra"]')
    with pytest.raises(manifest.ManifestError, match="extra"):         # a service with no script
        manifest.parse(two)
    both = two + '\nextra = "deploy/extra.initd"\n'
    assert manifest.parse(both).services == ("sample", "extra")
    stray = GOOD + 'other = "deploy/other.initd"\n'
    with pytest.raises(manifest.ManifestError, match="other"):         # a script for no service
        manifest.parse(stray)


@pytest.mark.parametrize("path", ["/etc/x", "../x", "deploy/../../x", "deploy//x", "", "deploy/x/"])
def test_repo_paths_must_be_relative_and_inside(path):
    with pytest.raises(manifest.ManifestError, match="init_scripts|path"):
        manifest.parse(GOOD.replace("deploy/sample.initd", path))
    cron = GOOD + f'[[cron]]\nname = "c"\nperiod = "daily"\nscript = "{path}"\n'
    with pytest.raises(manifest.ManifestError, match="cron|path"):
        manifest.parse(cron)


def _cron(name="backup", period="daily", script="deploy/backup.sh"):
    return GOOD + f'[[cron]]\nname = "{name}"\nperiod = "{period}"\nscript = "{script}"\n'


@pytest.mark.parametrize("period", ["15min", "hourly", "daily", "weekly", "monthly"])
def test_cron_periods_allowed(period):
    assert manifest.parse(_cron(period=period)).cron[0].period == period


@pytest.mark.parametrize("name", ["Backup", "-x", "a b", "x" * 41, "", "a/b", "a.b"])
def test_cron_names_rejected(name):
    with pytest.raises(manifest.ManifestError, match="cron"):
        manifest.parse(_cron(name=name))


@pytest.mark.parametrize("period", ["minutely", "yearly", "5min", ""])
def test_cron_periods_rejected(period):
    with pytest.raises(manifest.ManifestError, match="cron"):
        manifest.parse(_cron(period=period))


def test_cron_name_may_use_the_full_length_and_digits():
    assert manifest.parse(_cron(name="0" + "a" * 39)).cron[0].name == "0" + "a" * 39


def test_cron_duplicate_names_and_unknown_keys_rejected():
    twice = _cron() + '[[cron]]\nname = "backup"\nperiod = "hourly"\nscript = "deploy/b2.sh"\n'
    with pytest.raises(manifest.ManifestError, match="duplicate"):
        manifest.parse(twice)
    with pytest.raises(manifest.ManifestError, match="unknown key"):
        manifest.parse(_cron() + 'extra = 1\n')


def test_not_toml_is_a_manifest_error():
    with pytest.raises(manifest.ManifestError):
        manifest.parse("{{")


def test_wrong_types_are_manifest_errors():
    for bad in ('services = "sample"', 'data_dirs = "/var/lib/sample"', 'apk_packages = "x"',
                'service_user = 3', 'init_scripts = 3', 'cron = 3'):
        with pytest.raises(manifest.ManifestError):
            manifest.parse(_change(bad))


# ---------------------------------------------------------------- pins

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz checks="test (3.12),container"')


def _project(line: str = REL) -> registry.Project:
    return registry.parse_line(line, 1)


def test_pins_ok():
    assert manifest.check_pins(manifest.parse(GOOD), _project()) == []


@pytest.mark.parametrize("change, word", [
    ('service_user = "other"', "service_user"),
    ('services = ["sample", "extra"]', "extra"),          # plus its init script, added below
    ('data_dirs = ["/var/lib/elsewhere"]', "/var/lib/elsewhere"),
    ('data_dirs = ["/var/lib/sample", "/var/lib/sampler"]', "/var/lib/sampler"),   # a prefix is not a parent
])
def test_pins_violations_name_the_value(change, word):
    text = _change(change)
    if "extra" in change:
        text += '\nextra = "deploy/extra.initd"\n'
    problems = manifest.check_pins(manifest.parse(text), _project())
    assert len(problems) == 1 and word in problems[0]


def test_pins_report_every_violation():
    text = _change('service_user = "other"')
    text = _change('data_dirs = ["/var/lib/elsewhere"]', text)
    assert len(manifest.check_pins(manifest.parse(text), _project())) == 2


def test_pins_allow_a_subdirectory_of_a_pinned_data_dir():
    text = _change('data_dirs = ["/var/lib/sample/db", "/var/lib/sample"]')
    assert manifest.check_pins(manifest.parse(text), _project()) == []
    two = _project(REL + " data=/var/lib/sample,/var/lib/more")
    text = _change('data_dirs = ["/var/lib/more"]')
    assert manifest.check_pins(manifest.parse(text), two) == []


def test_pins_refuse_a_project_that_is_not_in_release_mode():
    recipe = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py", 1)
    problems = manifest.check_pins(manifest.parse(GOOD), recipe)
    assert problems and "release" in problems[0]


def test_cron_file_names_are_prefixed_with_the_project_id():
    # check_pins accepts any valid cron name; rootrel installs it as <id>-<name>, so two projects
    # can both have a "backup" job and neither can write another project's file.
    text = GOOD + '[[cron]]\nname = "backup"\nperiod = "daily"\nscript = "deploy/backup.sh"\n'
    assert manifest.check_pins(manifest.parse(text), _project()) == []


# ---------------------------------------------------------------- manifest-check

def _write(tmp_path, text=GOOD, name="app.toml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    path = tmp_path / "projects.conf"
    path.write_text(REL + "\n", encoding="utf-8")
    monkeypatch.setattr(cli, "REGISTRY", str(path))
    return path


def test_cli_manifest_check_exit_codes(tmp_path, capsys, registry_file):
    good = _write(tmp_path)
    assert cli.main(["manifest-check", good]) == 0
    assert cli.main(["manifest-check", good, "--project", "sample"]) == 0
    capsys.readouterr()

    bad = _write(tmp_path, _change('service_user = "other"'), "bad.toml")
    assert cli.main(["manifest-check", bad]) == 0                      # valid on its own
    assert cli.main(["manifest-check", bad, "--project", "sample"]) == 1
    out, err = capsys.readouterr()
    assert "service_user" in err and "other" in err

    broken = _write(tmp_path, "{{", "broken.toml")
    assert cli.main(["manifest-check", broken]) == 1
    assert cli.main(["manifest-check", str(tmp_path / "missing.toml")]) == 1
    assert cli.main(["manifest-check", good, "--project", "nope"]) == 1
    capsys.readouterr()


def test_cli_manifest_check_needs_no_registry_without_project(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "REGISTRY", str(tmp_path / "does-not-exist"))
    assert cli.main(["manifest-check", _write(tmp_path)]) == 0
    assert cli.main(["manifest-check", _write(tmp_path), "--project", "sample"]) == 1
    assert "registry" in capsys.readouterr().err


def test_cli_manifest_check_refuses_a_non_release_project(tmp_path, monkeypatch, capsys):
    path = tmp_path / "projects.conf"
    path.write_text("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py\n", encoding="utf-8")
    monkeypatch.setattr(cli, "REGISTRY", str(path))
    assert cli.main(["manifest-check", _write(tmp_path), "--project", "x"]) == 1
    assert "release" in capsys.readouterr().err


def test_cli_manifest_check_reads_at_most_the_size_limit(tmp_path, capsys):
    big = _write(tmp_path, GOOD + "# " + "x" * manifest.MAX_BYTES + "\n", "big.toml")
    assert cli.main(["manifest-check", big]) == 1
    assert "larger" in capsys.readouterr().err


MCP = ('sample-mcp name="Sample MCP" mode=release repo=example/app manifest=deploy/mcp/app.toml src={src} '
       'dest=/opt/sample-mcp service=sample-mcp user=sample-mcp health=http://127.0.0.1:8901/healthz')


def test_cli_manifest_check_without_a_path_reads_the_manifest_the_registry_names(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(registry, "SRC_PREFIXES", (str(tmp_path) + "/",))
    conf, src = tmp_path / "projects.conf", tmp_path / "app-mcp"
    conf.write_text(MCP.format(src=src) + "\nx name=X recipe=copy dest=/opt/x service=x files=a.py "
                    f"src={tmp_path}/x\n", encoding="utf-8")
    monkeypatch.setattr(cli, "REGISTRY", str(conf))
    (src / "deploy" / "mcp").mkdir(parents=True)
    _write(src / "deploy")                                             # the app's own, which must not be read
    assert cli.main(["manifest-check", "--project", "sample-mcp"]) == 1
    assert f"cannot read {src}/deploy/mcp/app.toml" in capsys.readouterr().err
    _write(src / "deploy" / "mcp", GOOD.replace("sample", "sample-mcp"))
    assert cli.main(["manifest-check", "--project", "sample-mcp"]) == 0
    assert f"{src}/deploy/mcp/app.toml: manifest OK, inside the pins of sample-mcp" in capsys.readouterr().out
    assert cli.main(["manifest-check", str(src / "deploy/app.toml"), "--project", "sample-mcp"]) == 1
    assert "service_user 'sample' is not the registered user 'sample-mcp'" in capsys.readouterr().err
    assert cli.main(["manifest-check", "--project", "x"]) == 1
    assert cli.main(["manifest-check"]) == 2
