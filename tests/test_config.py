from agent_top.config import DEFAULTS, load_config


def test_missing_and_invalid_give_defaults(tmp_path):
    assert load_config(tmp_path / "nope.toml") == DEFAULTS
    bad = tmp_path / "bad.toml"
    bad.write_text("[storage\n")
    assert load_config(bad) == DEFAULTS


def test_merge_and_type_check(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[storage]\nsamples_retention_hours = 12\n[alerts]\nenabled = "yes"\nwait_seconds = 5\n')
    cfg = load_config(f)
    assert cfg["storage"] == {"samples_retention_hours": 12, "samples_downsample_after_hours": 6}
    assert cfg["alerts"]["enabled"] is False
    assert cfg["alerts"]["wait_seconds"] == 5
