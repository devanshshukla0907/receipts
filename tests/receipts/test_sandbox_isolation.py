"""Sandbox runtime selection: strongest available isolation tier, never a silent downgrade of a forced choice."""

from __future__ import annotations

import pytest

from irtg.receipts import sandbox


def _host(monkeypatch, runtimes, kvm, env):
    monkeypatch.setattr(sandbox, "_installed_runtimes", lambda: tuple(runtimes))
    monkeypatch.setattr(sandbox, "_kvm_available", lambda: kvm)
    if env is None:
        monkeypatch.delenv("IRTG_SANDBOX_RUNTIME", raising=False)
    else:
        monkeypatch.setenv("IRTG_SANDBOX_RUNTIME", env)


@pytest.mark.parametrize(("runtimes", "kvm", "env", "want", "tier"), [
    (["runc", "runsc", "kata-fc"], True, "auto", "kata-fc", "microvm"),     # microVM when KVM exists
    (["runc", "runsc", "kata-fc"], False, "auto", "runsc", "gvisor"),       # no KVM: kata cannot boot
    (["runc", "runsc"], True, "auto", "runsc", "gvisor"),
    (["runc"], True, "auto", None, "container"),
    (["runc", "runsc"], False, "runsc", "runsc", "gvisor"),                 # explicit choice is kept
    (["runc", "runsc"], False, None, None, "container"),                    # unset = Docker default
])
def test_select_runtime(monkeypatch, runtimes, kvm, env, want, tier) -> None:
    _host(monkeypatch, runtimes, kvm, env)
    assert sandbox.select_runtime() == want
    iso = sandbox.isolation()
    assert iso["tier"] == tier
    assert (iso["upgrade"] == "") == (tier == "microvm")
    assert sandbox._runtime() == (["--runtime", want] if want else [])
