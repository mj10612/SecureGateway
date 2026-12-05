"""Preview provenance must describe the policy that produced the output (#354)."""
import time

import pytest

from secure_gateway import admin_preview
from secure_gateway.gateway import PrivacyGateway


@pytest.mark.parametrize('mode', ['prose', 'code'])
def test_preview_reports_masking_snapshot_when_policy_changes_during_alignment(tmp_path, monkeypatch, mode):
    with PrivacyGateway(('127.0.0.1', 0), 'fixture-token', state_dir=tmp_path) as gateway:
        gateway.set_mask_rules(['meadow'])
        initial = gateway.get_policy_snapshot()
        align = admin_preview.derive_spans
        changed = False

        def change_policy_after_alignment(*args, **kwargs):
            nonlocal changed
            spans = align(*args, **kwargs)
            if not changed:
                gateway.set_mask_rules(['different', 'another'])
                gateway.set_domain_policy({'defense': False, 'automotive': False, 'semiconductor': False})
                changed = True
            return spans

        monkeypatch.setattr(admin_preview, 'derive_spans', change_policy_after_alignment)
        result = admin_preview._execute_preview(gateway, 'meadow', mode, 'en', None, time.monotonic() + 120)
        assert 'meadow' not in result['masked']
        assert result['policy']['forced_rule_count'] == 1
        assert result['policy']['domains'] == initial['domain_policy']
        assert result['policy']['domain_policy_version'] == initial['domain_policy_version']
        assert 'meadow' not in str(result['policy'])
        subsequent = admin_preview._execute_preview(gateway, 'meadow', mode, 'en', None, time.monotonic() + 120)
        assert subsequent['policy']['forced_rule_count'] == 2
        assert subsequent['policy']['domains'] == dict.fromkeys(initial['domain_policy'], False)
        assert gateway.sessions == {}


def test_policy_snapshot_waits_for_policy_update_transaction(tmp_path):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    with PrivacyGateway(('127.0.0.1', 0), 'fixture-token', state_dir=tmp_path) as gateway:
        started = Event()

        def snapshot():
            started.set()
            return gateway.get_policy_snapshot()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with gateway.admission:
                future = pool.submit(snapshot)
                assert started.wait(2)
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.2)
                gateway.set_mask_rules(['meadow'])
                gateway.set_domain_policy({'defense': False, 'automotive': False, 'semiconductor': False})
            captured = future.result(timeout=2)
        assert captured['forced_rules'] == ('meadow',)
        assert captured['domain_policy'] == dict.fromkeys(captured['domain_policy'], False)
        assert captured['domain_policy_version'] == gateway.get_policy_snapshot()['domain_policy_version']


def test_snapshot_does_not_hold_policy_lock_while_catalog_is_loading(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    with PrivacyGateway(('127.0.0.1', 0), 'fixture-token', state_dir=tmp_path) as gateway:
        catalog = gateway.domain_catalog
        loading, release = Event(), Event()
        original = PrivacyGateway.domain_catalog

        def delayed_catalog(self):
            loading.set()
            assert release.wait(5)
            return catalog

        monkeypatch.setattr(PrivacyGateway, 'domain_catalog', property(delayed_catalog, original.fset))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(gateway.get_policy_snapshot)
            try:
                assert loading.wait(2)
                acquired = gateway.admission.acquire(timeout=0.2)
                if acquired:
                    gateway.admission.release()
                assert acquired, 'Catalog loading must not block admission or policy edits'
            finally:
                release.set()
            assert future.result(timeout=2)['manifest_version'] == catalog.version
