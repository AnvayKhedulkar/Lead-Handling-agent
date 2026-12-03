"""Check the WhatsApp conversion rules against representative Markdown.
Keep ordinary punctuation and paragraph breaks in the result.
"""

from app.whatsapp.formatting import to_whatsapp


def test_whatsapp_formatting():
    source = (
        "  \n# **Listings**\n\n\n"
        "| Name | Price |\n| --- | ---: |\n| **Sample** | 50 lakh |\n\n"
        "```text\nCall us\n```\n\n"
        "Buy | Rent   "
    )
    assert to_whatsapp(source) == (
        "*Listings*\n\n- Name | Price\n- *Sample* | 50 lakh\n\nCall us\n\nBuy | Rent"
    )
