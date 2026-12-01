"""
WhatsApp "click to chat" links and tamper-proof share links for patient documents.

Share links are signed with SECRET_KEY (django.core.signing), so they need no
database column and cannot be guessed or edited to open someone else's document.
"""
import re
from urllib.parse import quote

from django.core import signing

_SALTS = {
    'opd_receipt': 'share.opd_receipt.v1',
    'pharmacy_bill': 'share.pharmacy_bill.v1',
}


def make_share_token(kind, pk):
    return signing.Signer(salt=_SALTS[kind]).sign(str(pk))


def read_share_token(kind, token):
    """Return the object id inside a share token, or None if it is invalid/tampered."""
    try:
        return signing.Signer(salt=_SALTS[kind]).unsign(token or '')
    except signing.BadSignature:
        return None


def whatsapp_number(phone):
    """
    Indian mobile number in the form WhatsApp expects (91XXXXXXXXXX), or '' if the
    number cannot be a valid Indian mobile.
    """
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in '6789':
        return ''
    return '91' + digits


def display_number(phone):
    """'98765 43210' for showing staff which number the message will go to."""
    n = whatsapp_number(phone)
    return f'{n[2:7]} {n[7:]}' if n else ''


def whatsapp_link(phone, text):
    """wa.me link that opens this patient's chat with the message typed in, or ''."""
    number = whatsapp_number(phone)
    if not number:
        return ''
    return f'https://wa.me/{number}?text={quote(text)}'
