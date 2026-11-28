"""
Indian Currency to Words Converter.
Zero external dependencies, precise decimal arithmetic.
Generates official wording such as:
'Rupees One Lakh Twenty-Five Thousand Only'
"""
from decimal import Decimal

_ONES = [
    "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen"
]

_TENS = [
    "", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"
]


def _two_digits_to_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens = n // 10
    ones = n % 10
    if ones == 0:
        return _TENS[tens]
    return f"{_TENS[tens]} {_ONES[ones]}"


def _three_digits_to_words(n: int) -> str:
    hundreds = n // 100
    remainder = n % 100
    parts = []
    if hundreds > 0:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if remainder > 0:
        parts.append(_two_digits_to_words(remainder))
    return " ".join(parts)


def amount_to_words_inr(amount: Decimal | float | int) -> str:
    """
    Converts numeric amount into Indian Currency Words.
    e.g. 100000 -> Rupees One Lakh Only
    """
    dec = Decimal(str(amount)).quantize(Decimal("0.01"))
    if dec < 0:
        prefix = "Minus "
        dec = abs(dec)
    else:
        prefix = ""

    rupees = int(dec)
    paise = int((dec - Decimal(rupees)) * 100)

    if rupees == 0 and paise == 0:
        return f"{prefix}Rupees Zero Only"

    rupee_parts = []

    # Indian Number System groupings:
    # Crores (10,000,000+)
    crores = rupees // 10000000
    rem = rupees % 10000000

    # Lakhs (100,000)
    lakhs = rem // 100000
    rem = rem % 100000

    # Thousands (1,000)
    thousands = rem // 1000
    rem = rem % 1000

    # Hundreds and below (999)
    hundreds = rem

    if crores > 0:
        rupee_parts.append(f"{amount_to_words_inr(crores).replace('Rupees ', '').replace(' Only', '')} Crore")

    if lakhs > 0:
        rupee_parts.append(f"{_two_digits_to_words(lakhs)} Lakh")

    if thousands > 0:
        rupee_parts.append(f"{_two_digits_to_words(thousands)} Thousand")

    if hundreds > 0:
        rupee_parts.append(_three_digits_to_words(hundreds))

    rupees_str = " ".join(rupee_parts).strip()
    result = []
    if rupees_str:
        result.append(f"{prefix}Rupees {rupees_str}")

    if paise > 0:
        paise_str = _two_digits_to_words(paise)
        if result:
            result.append(f"and {paise_str} Paise")
        else:
            result.append(f"{prefix}{paise_str} Paise")

    result.append("Only")
    return " ".join(result)
