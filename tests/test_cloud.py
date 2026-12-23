"""TP-Link cloud helpers (no network)."""
import base64
import hashlib
import hmac

from custom_components.tapo_rv30 import cloud


def test_signed_headers_match_app_scheme():
    body = b'{"a":1}'
    h = cloud._signed_headers("/api/v2/account/login", body)
    md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
    assert h["Content-MD5"] == md5
    parts = dict(p.split("=", 1) for p in h["X-Authorization"].split(", "))
    assert parts["Timestamp"] == "9999999999" and parts["AccessKey"] == cloud.ACCESS_KEY
    msg = f"{md5}\n9999999999\n{parts['Nonce']}\n/api/v2/account/login".encode()
    assert parts["Signature"] == hmac.new(cloud.SECRET_KEY.encode(), msg, hashlib.sha1).hexdigest()


def test_pick_thing():
    things = [{"thingName": "A", "deviceType": "SMART.TAPOPLUG", "mac": "AA-BB-CC-DD-EE-FF"},
              {"thingName": "B", "deviceType": "SMART.TAPOROBOVAC", "mac": "11-22-33-44-55-66"}]
    assert cloud.pick_thing(things, "A", None)["thingName"] == "A"
    assert cloud.pick_thing(things, None, "11:22:33:44:55:66")["thingName"] == "B"
    assert cloud.pick_thing(things, "zz", None)["thingName"] == "B"
    assert cloud.pick_thing(things + [dict(things[1], thingName="C")], None, None) is None


class _FakeCloud:
    def __init__(self, bodies, md5s):
        self.bodies, self.md5s = bodies, md5s

    def map_backups(self, thing):
        return [{"mapId": i, "timestamp": 1, "mapUrl": f"u{i}", "mapMd5": m}
                for i, m in enumerate(self.md5s)]

    def download(self, url):
        return self.bodies[int(url[1:])]


def _run_fetch(monkeypatch, tmp_path, bodies, md5s):
    fake = _FakeCloud(bodies, md5s)
    monkeypatch.setattr(cloud, "_connect", lambda *a, **k: (fake, {}))
    return cloud.fetch_backups(None, "u", "p", "t", str(tmp_path), False)


def test_fetch_backups_skips_md5_mismatch(monkeypatch, tmp_path):
    good = b'{"a": 1}'
    good_md5 = hashlib.md5(good).hexdigest()
    out = _run_fetch(monkeypatch, tmp_path, [good, b'{"a"'], [good_md5, good_md5])
    ok, bad = out["backups"]
    assert ok["md5_matches"] and ok["file"] == "cloud_0_1.bin" and "error" not in ok
    assert (tmp_path / "cloud_0_1.bin").read_bytes() == good
    assert not bad["md5_matches"] and "MD5 mismatch" in bad["error"] and "file" not in bad
    assert not (tmp_path / "cloud_1_1.bin").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cloud_0_1.bin"]


def test_fetch_backups_keeps_good_file_on_bad_redownload(monkeypatch, tmp_path):
    good = b'{"a": 1}'
    (tmp_path / "cloud_0_1.bin").write_bytes(good)
    out = _run_fetch(monkeypatch, tmp_path, [b"trunc"], [hashlib.md5(good).hexdigest()])
    assert "error" in out["backups"][0]
    assert (tmp_path / "cloud_0_1.bin").read_bytes() == good


def test_write_atomic_failure_keeps_old_file(monkeypatch, tmp_path):
    target = tmp_path / "x.bin"
    target.write_bytes(b"old")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(cloud.os, "replace", boom)
    try:
        cloud._write_atomic(str(target), b"new")
        raise AssertionError("expected OSError")
    except OSError:
        pass
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["x.bin"]
