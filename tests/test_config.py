import pytest
from pydantic import ValidationError

from vesper.config import load_config


def test_defaults_without_file(tmp_path):
    assert load_config(tmp_path / "none.toml").wakeword.threshold == 0.5


def test_override_and_typo(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[wakeword]\nthreshold = 0.6\n")
    assert load_config(p).wakeword.threshold == 0.6
    p.write_text("[wakeword]\nthreshold = 'high'\n")
    with pytest.raises(ValidationError):
        load_config(p)
