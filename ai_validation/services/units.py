import logging
import re
import unicodedata
from decimal import Decimal

logger = logging.getLogger(__name__)

_TONNES_ALIASES = frozenset({
    't', 'ton', 'tons', 'tonne', 'tonnes', 'tco2', 'tco2e',
    'metricton', 'metrictons', 'metrictonne', 'metrictonnes', 'mt',
})
_KG_ALIASES = frozenset({
    'kg', 'kgs', 'kilogram', 'kilograms', 'kgco2', 'kgco2e',
})
_GAS_SUFFIXES = ('co2e', 'co2')
_TONNES_UNITS = frozenset({'tonnes', 'metric_tons'})


def _compact(unit):
    text = unicodedata.normalize('NFKD', str(unit)).lower()
    return re.sub(r'[^a-z0-9]', '', text)


def normalize_co2_unit(unit):
    if unit is None or not str(unit).strip():
        return ''

    key = _compact(unit)
    candidates = [key] + [
        key[:-len(s)] for s in _GAS_SUFFIXES if key.endswith(s) and len(key) > len(s)
    ]
    for candidate in candidates:
        if candidate in _TONNES_ALIASES:
            return 'tonnes'
        if candidate in _KG_ALIASES:
            return 'kg'

    logger.warning("normalize_co2_unit: unrecognised CO2 unit %r, leaving blank", unit)
    return ''


def to_tonnes(value, unit):
    if value is None:
        return None
    if unit == 'kg':
        return Decimal(value) / Decimal('1000')
    if unit in _TONNES_UNITS:
        return Decimal(value)
    return None
