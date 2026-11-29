"""Invalid correction expiry must fail before building session protection (#354)."""
import pytest

from secure_gateway.gateway import GatewaySession
from secure_gateway.gateway_features import GatewayFeatures


TERM = 'meadow'
TEXT = 'Review meadow before publication.'


def policy(expires_at, *, revoked=False):
    return {'trusted_project': 'alpha', 'workspace': 'alpha', 'language': 'en',
            'policyrecords': [{'term': TERM, 'project': 'alpha', 'language': 'en',
                              'source': 'explicit-local-correction',
                              'expires_at': expires_at, 'revoked': revoked}]}


@pytest.mark.parametrize('expiry', [float('nan'), float('inf'), float('-inf')])
@pytest.mark.parametrize('field', ['policyrecords', 'public_records'])
@pytest.mark.parametrize('versioned', [False, True])
def test_nonfinite_correction_expiry_is_rejected(expiry, field, versioned):
    value = policy(expiry)
    if versioned:
        value['policyrecords'][0].update(policy_version=1, created_at=1.0)
    if field == 'public_records':
        value[field] = value.pop('policyrecords')
    with pytest.raises(ValueError, match='Invalid.*correction') as error:
        GatewayFeatures(scoped_corrections=value)
    assert TERM not in str(error.value)


@pytest.mark.parametrize('expiry', [4102444800, 4102444800.0])
def test_valid_future_correction_protects_and_restores(expiry):
    features = GatewayFeatures(scoped_corrections=policy(expiry))
    session = GatewaySession(natural_language='en', features=features)
    masked = session.mask(TEXT)
    assert TERM not in masked
    assert session.restore(masked) == TEXT


@pytest.mark.parametrize('expiry,revoked', [(1.0, False), (4102444800, True)])
def test_expired_or_revoked_finite_correction_stays_inactive(expiry, revoked):
    features = GatewayFeatures(scoped_corrections=policy(expiry, revoked=revoked))
    assert features.correction_terms == ()
    assert TERM in GatewaySession(natural_language='en', features=features).mask(TEXT)
