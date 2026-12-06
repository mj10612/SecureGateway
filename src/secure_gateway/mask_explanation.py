"""Isolated, bounded explanations of the CLI engine's actual masking output."""
from __future__ import annotations

import time

from secure_gateway.engine.masking_engine import MaskingEngine
from secure_gateway.models import MaskMode, SurrogateStrategy
from secure_gateway.session import PrivacySession
from secure_gateway.span_derivation import derive_spans

MAX_EXPLAIN_BYTES = 256 * 1024
EXPLAIN_SECONDS = 10.0


def explain_mask(text, *, mode, strategy, max_mapping_bytes=None, **options):
    """Return output offsets and policy facts, never original mapping values.

    The deadline is checked cooperatively before/after masking and throughout
    alignment; it is not a hard process timeout for the masking engine.
    """
    if len(text.encode('utf-8')) > MAX_EXPLAIN_BYTES:
        raise ValueError('Explanation input exceeds 256 KiB')
    deadline = time.monotonic() + EXPLAIN_SECONDS

    def check_deadline():
        if time.monotonic() >= deadline:
            raise TimeoutError('Explanation deadline exceeded')

    engine = MaskingEngine(max_input_bytes=MAX_EXPLAIN_BYTES)
    session = PrivacySession('explain', MaskMode(mode), SurrogateStrategy(strategy))
    try:
        if max_mapping_bytes is not None:
            session.generator.max_mapping_bytes = min(session.generator.max_mapping_bytes, max_mapping_bytes)
        check_deadline()
        started = time.perf_counter()
        result = engine.mask_text(text, session.session_id, session.generator,
                                  session.forward_store, session.reverse_store,
                                  mode=MaskMode(mode), **options)
        check_deadline()
        uncertain, spans = derive_spans(dict(session.reverse_store), text, result.masked_text,
                                       restore_fn=lambda value: engine.unmask(value, session.session_id,
                                                                             session.reverse_store).unmasked_text,
                                       check_deadline=check_deadline)
        check_deadline()
        return {'masked': result.masked_text, 'spans': spans, 'uncertain': uncertain,
                'policy': {'mode': mode, 'prose_mode': mode,
                           'selected_language': result.detected_language, 'strategy': strategy,
                           'mask_numbers': bool(options.get('mask_numbers')),
                           'common_word_count': len(set(options.get('common_vocabulary') or ())),
                           'preserve_count': len(set(options.get('custom_preserve') or ())),
                           'code_language': result.code_language,
                           'forced_rule_count': len(set(options.get('sensitive_terms') or ())),
                           'domains': dict.fromkeys(('defense', 'automotive', 'semiconductor'), False),
                           'domain_policy_version': None, 'policy_source': 'cli-engine'},
                'stats': {'replacement_count': len(spans),
                          'unique_alias_count': len({span['alias'] for span in spans}),
                          'duration_ms': round((time.perf_counter() - started) * 1000, 2)}}
    finally:
        session.clear()
