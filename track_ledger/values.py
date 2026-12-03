import json
import re
from fractions import Fraction


class Rejected(Exception):
    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(code)


def require(condition, code, detail=None):
    if not condition:
        raise Rejected(code, detail)


def name(value):
    require(isinstance(value, str) and bool(value.strip()), 'invalid_identity')
    return value


def number(value, minimum=None, *, integer=False, positive=False, ratio=False):
    if ratio and isinstance(value, dict):
        require(set(value) == {'numerator', 'denominator'}, 'invalid_number')
        result = Fraction(number(value['numerator'], integer=True), number(
            value['denominator'], integer=True, positive=True))
    else:
        require(type(value) is int or (isinstance(value, str) and
                re.fullmatch(r'[+-]?[0-9]+(?:\.[0-9]{1,9})?', value)), 'invalid_number')
        if isinstance(value, str):
            sign = -1 if value.startswith('-') else 1
            whole, dot, decimals = value.lstrip('+-').partition('.')
            whole = whole.lstrip('0') or '0'
            require(len(whole) <= 13, 'invalid_number')
            result = sign * Fraction(whole + dot + decimals)
        else:
            result = Fraction(value)
    require(abs(result) <= 10**12 and (not integer or result.denominator == 1), 'invalid_number')
    require((minimum is None or result >= minimum) and (not positive or result > 0), 'number_out_of_range')
    return int(result) if integer else result


def encode(value):
    if isinstance(value, Fraction):
        return {'numerator': value.numerator, 'denominator': value.denominator}
    raise TypeError(type(value))


def dump(value):
    return json.dumps(value, default=encode, ensure_ascii=False, sort_keys=True, allow_nan=False)


def load(value):
    def decode(obj):
        if set(obj) == {'numerator', 'denominator'}:
            return Fraction(obj['numerator'], obj['denominator'])
        return obj
    return json.loads(value, object_hook=decode)


def unique(values):
    require(isinstance(values, list), 'invalid_relationship')
    result = [name(v) for v in values]
    require(len(set(result)) == len(result), 'duplicate_relationship')
    return result


def pair(values, minimum=None):
    require(isinstance(values, list) and len(values) == 2, 'invalid_pair')
    return [number(v, minimum) for v in values]
