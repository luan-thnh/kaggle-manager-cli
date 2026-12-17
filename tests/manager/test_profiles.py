import os
from kgm.cli import accounts, configure, current, profile
import pytest


def test_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv('KGS_HOME', str(tmp_path / 'profiles'))
    token = tmp_path / 'token'; token.write_text('KGAT_' + 'a'*32)
    accounts(['add','lab','--file',str(token)])
    accounts(['use','lab'])
    assert current() == 'lab'
    monkeypatch.setenv('KAGGLE_USERNAME','wrong')
    configure('lab')
    assert 'KAGGLE_USERNAME' not in os.environ
    assert os.environ['KAGGLE_API_TOKEN'] == token.read_text()
    assert (profile('lab') / 'access_token').stat().st_mode & 0o777 == 0o600
    accounts(['remove','lab','-y'])
    assert current() is None


def test_invalid_name():
    with pytest.raises(ValueError):
        profile('../bad')


@pytest.mark.parametrize('name', ['', '.', '..', '../escape', '/absolute', 'a/b', 'a b'])
def test_reject_unsafe_names(name):
    with pytest.raises(ValueError):
        profile(name)


def test_missing_profile(tmp_path, monkeypatch):
    monkeypatch.setenv('KGS_HOME', str(tmp_path))
    with pytest.raises(ValueError, match='Unknown profile'):
        configure('missing')


def test_invalid_token(tmp_path, monkeypatch):
    monkeypatch.setenv('KGS_HOME', str(tmp_path / 'profiles'))
    token = tmp_path / 'token'
    token.write_text('invalid')
    with pytest.raises(ValueError):
        accounts(['add', 'lab', '--file', str(token)])
    assert not profile('lab').exists()


def test_two_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv('KGS_HOME', str(tmp_path / 'profiles'))
    for name, char in [('first', 'a'), ('second', 'b')]:
        token = tmp_path / name
        token.write_text('KGAT_' + char * 32)
        accounts(['add', name, '--file', str(token)])
    accounts(['use', 'first'])
    configure('second')
    assert current() == 'first'
    assert os.environ['KAGGLE_API_TOKEN'] == 'KGAT_' + 'b' * 32
    configure('first')
    assert os.environ['KAGGLE_API_TOKEN'] == 'KGAT_' + 'a' * 32
