"""Static factual catalog of PaperPull provider archive metadata.

Generated from pinned PaperPull upstream metadata (MIT-compatible factual
table only; contains no upstream code or runtime dependency).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

UPSTREAM_VERSION: str = '0.82.0'

SchemaKind = Literal["document", "account", "receipt"]
Maturity = Literal["tested", "untested", "shell"]


@dataclass(frozen=True)
class Provider:
    name: str
    filename: str
    schema: SchemaKind
    shell: bool = False
    maturity: Maturity = "tested"


CATALOG: dict[str, Provider] = {
    'aafmaa': Provider(name='AAFMAA', filename='AAFMAA Document Index.csv', schema='document', shell=False, maturity='tested'),
    'adp': Provider(name='ADP Workforce Now', filename='ADP Workforce Now Document Index.csv', schema='document', shell=False, maturity='tested'),
    'affirm': Provider(name='Affirm', filename='Affirm Document Index.csv', schema='document', shell=False, maturity='tested'),
    'aliexpress': Provider(name='AliExpress', filename='AliExpress Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ally': Provider(name='Ally', filename='Ally Document Index.csv', schema='document', shell=False, maturity='tested'),
    'alpaca': Provider(name='Alpaca', filename='Alpaca Document Index.csv', schema='document', shell=False, maturity='tested'),
    'amazon': Provider(name='Amazon', filename='Amazon Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'amazonvisa': Provider(name='Amazon Visa', filename='Amazon Visa Document Index.csv', schema='document', shell=False, maturity='tested'),
    'amex': Provider(name='American Express', filename='American Express Document Index.csv', schema='document', shell=False, maturity='tested'),
    'amexbanking': Provider(name='American Express Banking', filename='American Express Banking Document Index.csv', schema='document', shell=False, maturity='tested'),
    'amfam': Provider(name='American Family', filename='American Family Document Index.csv', schema='document', shell=False, maturity='untested'),
    'anthem': Provider(name='Anthem', filename='Anthem Document Index.csv', schema='document', shell=False, maturity='tested'),
    'aok': Provider(name='AOK', filename='AOK Document Index.csv', schema='document', shell=False, maturity='untested'),
    'apple': Provider(name='Apple', filename='Apple Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'applecard': Provider(name='Apple Card', filename='Apple Card Document Index.csv', schema='document', shell=False, maturity='tested'),
    'att': Provider(name='AT&T', filename='AT&T Document Index.csv', schema='document', shell=False, maturity='tested'),
    'bbva': Provider(name='BBVA', filename='BBVA Document Index.csv', schema='document', shell=False, maturity='tested'),
    'bestbuy': Provider(name='Best Buy', filename='Best Buy Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'bilt': Provider(name='Bilt', filename='Bilt Document Index.csv', schema='document', shell=False, maturity='tested'),
    'bofa': Provider(name='Bank of America', filename='Bank of America Document Index.csv', schema='document', shell=False, maturity='tested'),
    'bwbank': Provider(name='BW-Bank', filename='BW-Bank Document Index.csv', schema='document', shell=False, maturity='untested'),
    'capitalone': Provider(name='Capital One', filename='Capital One Document Index.csv', schema='account', shell=False, maturity='tested'),
    'cetera': Provider(name='Cetera', filename='Cetera Document Index.csv', schema='document', shell=False, maturity='tested'),
    'chase': Provider(name='Chase', filename='Chase Document Index.csv', schema='document', shell=False, maturity='tested'),
    'chasebusiness': Provider(name='Chase Business', filename='Chase Business Document Index.csv', schema='document', shell=False, maturity='tested'),
    'check24': Provider(name='CHECK24', filename='CHECK24 Document Index.csv', schema='document', shell=False, maturity='untested'),
    'cibc': Provider(name='CIBC', filename='CIBC Document Index.csv', schema='document', shell=True, maturity='shell'),
    'citi': Provider(name='Citi', filename='Citi Document Index.csv', schema='document', shell=False, maturity='tested'),
    'cloudflare': Provider(name='Cloudflare', filename='Cloudflare Document Index.csv', schema='document', shell=False, maturity='tested'),
    'coinbase': Provider(name='Coinbase', filename='Coinbase Document Index.csv', schema='document', shell=False, maturity='tested'),
    'comdirect': Provider(name='comdirect', filename='comdirect Document Index.csv', schema='document', shell=False, maturity='untested'),
    'consorsbank': Provider(name='Consorsbank', filename='Consorsbank Document Index.csv', schema='document', shell=False, maturity='untested'),
    'costco': Provider(name='Costco', filename='Costco Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'direkt1822': Provider(name='1822direkt', filename='1822direkt Document Index.csv', schema='document', shell=False, maturity='tested'),
    'discoverbank': Provider(name='Discover Bank', filename='Discover Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'discovercard': Provider(name='Discover', filename='Discover Document Index.csv', schema='document', shell=False, maturity='tested'),
    'dkb': Provider(name='DKB', filename='DKB Document Index.csv', schema='document', shell=False, maturity='tested'),
    'dominion': Provider(name='Dominion Energy', filename='Dominion Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ebay': Provider(name='eBay', filename='eBay Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'etrade': Provider(name='ETRADE', filename='ETRADE Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ezpassva': Provider(name='E-ZPass Virginia', filename='E-ZPass Virginia Document Index.csv', schema='document', shell=False, maturity='tested'),
    'fairfaxwater': Provider(name='Fairfax Water', filename='Fairfax Water Document Index.csv', schema='document', shell=False, maturity='tested'),
    'fedex': Provider(name='FedEx', filename='FedEx Document Index.csv', schema='document', shell=False, maturity='untested'),
    'fidelity': Provider(name='Fidelity', filename='Fidelity Document Index.csv', schema='document', shell=False, maturity='tested'),
    'fidelitydirect': Provider(name='Fidelity Direct', filename='Fidelity Direct Document Index.csv', schema='document', shell=False, maturity='untested'),
    'firsthorizon': Provider(name='First Horizon', filename='First Horizon Document Index.csv', schema='document', shell=False, maturity='tested'),
    'gap': Provider(name='Gap', filename='Gap Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'github': Provider(name='GitHub', filename='GitHub Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'golden1': Provider(name='Golden 1', filename='Golden 1 Document Index.csv', schema='document', shell=False, maturity='tested'),
    'hanseatic': Provider(name='Hanseatic Bank', filename='Hanseatic Bank Document Index.csv', schema='document', shell=False, maturity='untested'),
    'homedepot': Provider(name='Home Depot', filename='Home Depot Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'ibkr': Provider(name='Interactive Brokers', filename='Interactive Brokers Document Index.csv', schema='account', shell=False, maturity='tested'),
    'ing': Provider(name='ING', filename='ING Document Index.csv', schema='document', shell=False, maturity='tested'),
    'invest529': Provider(name='Invest529', filename='Invest529 Document Index.csv', schema='document', shell=False, maturity='tested'),
    'irs': Provider(name='IRS', filename='IRS Document Index.csv', schema='document', shell=False, maturity='tested'),
    'kaiser': Provider(name='Kaiser Permanente', filename='Kaiser Permanente Document Index.csv', schema='document', shell=False, maturity='tested'),
    'kroger': Provider(name='Kroger', filename='Kroger Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'lowes': Provider(name="Lowe's", filename="Lowe's Receipt Index.csv", schema='receipt', shell=False, maturity='tested'),
    'marcus': Provider(name='Marcus', filename='Marcus Document Index.csv', schema='document', shell=False, maturity='tested'),
    'marinwater': Provider(name='Marin Water', filename='Marin Water Document Index.csv', schema='document', shell=False, maturity='tested'),
    'mbna': Provider(name='MBNA', filename='MBNA Document Index.csv', schema='document', shell=True, maturity='shell'),
    'meijer': Provider(name='Meijer', filename='Meijer Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'mercury': Provider(name='Mercury', filename='Mercury Document Index.csv', schema='document', shell=False, maturity='tested'),
    'mtb': Provider(name='M&T Bank', filename='M&T Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'myecp': Provider(name='MILITARY STAR', filename='MILITARY STAR Document Index.csv', schema='document', shell=False, maturity='tested'),
    'mypay': Provider(name='DFAS myPay', filename='DFAS myPay Document Index.csv', schema='document', shell=False, maturity='tested'),
    'navyfederal': Provider(name='Navy Federal', filename='Navy Federal Document Index.csv', schema='document', shell=False, maturity='tested'),
    'nelnet': Provider(name='Nelnet', filename='Nelnet Document Index.csv', schema='document', shell=False, maturity='tested'),
    'netbenefits': Provider(name='NetBenefits', filename='NetBenefits Document Index.csv', schema='document', shell=False, maturity='tested'),
    'newrez': Provider(name='Newrez', filename='Newrez Document Index.csv', schema='document', shell=False, maturity='tested'),
    'norisbank': Provider(name='norisbank', filename='norisbank Document Index.csv', schema='document', shell=False, maturity='untested'),
    'nwnatural': Provider(name='NW Natural', filename='NW Natural Document Index.csv', schema='document', shell=False, maturity='tested'),
    'officedepot': Provider(name='Office Depot', filename='Office Depot Document Index.csv', schema='document', shell=True, maturity='shell'),
    'optum': Provider(name='Optum Bank', filename='Optum Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'paylocity': Provider(name='Paylocity', filename='Paylocity Document Index.csv', schema='document', shell=False, maturity='tested'),
    'paypal': Provider(name='PayPal', filename='PayPal Document Index.csv', schema='document', shell=False, maturity='tested'),
    'pge': Provider(name='PG&E', filename='PG&E Document Index.csv', schema='document', shell=False, maturity='tested'),
    'poppins': Provider(name='Poppins', filename='Poppins Document Index.csv', schema='document', shell=False, maturity='tested'),
    'portlandgeneral': Provider(name='Portland General Electric', filename='Portland General Electric Document Index.csv', schema='document', shell=False, maturity='tested'),
    'progressive': Provider(name='Progressive', filename='Progressive Document Index.csv', schema='document', shell=True, maturity='shell'),
    'raisin': Provider(name='Raisin', filename='Raisin Document Index.csv', schema='document', shell=False, maturity='untested'),
    'redcard': Provider(name='Target Circle Card', filename='Target Circle Card Document Index.csv', schema='document', shell=False, maturity='tested'),
    'renaultbank': Provider(name='Renault Bank direkt', filename='Renault Bank direkt Document Index.csv', schema='document', shell=False, maturity='tested'),
    'republicservices': Provider(name='Republic Services', filename='Republic Services Document Index.csv', schema='document', shell=False, maturity='untested'),
    'robinhood': Provider(name='Robinhood', filename='Robinhood Document Index.csv', schema='document', shell=False, maturity='tested'),
    'rocketmortgage': Provider(name='Rocket Mortgage', filename='Rocket Mortgage Document Index.csv', schema='document', shell=True, maturity='shell'),
    'samsclub': Provider(name="Sam's Club", filename="Sam's Club Document Index.csv", schema='document', shell=True, maturity='shell'),
    'santander': Provider(name='Santander 1Plus Visa Card', filename='Santander 1Plus Visa Card Document Index.csv', schema='document', shell=False, maturity='untested'),
    'santanderus': Provider(name='Santander Bank', filename='Santander Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'sba': Provider(name='SBA', filename='SBA Document Index.csv', schema='document', shell=False, maturity='untested'),
    'scalable': Provider(name='Scalable Capital', filename='Scalable Capital Document Index.csv', schema='document', shell=False, maturity='untested'),
    'schwab': Provider(name='Charles Schwab', filename='Charles Schwab Document Index.csv', schema='account', shell=False, maturity='tested'),
    'sdge': Provider(name='SDG&E', filename='SDG&E Document Index.csv', schema='document', shell=False, maturity='tested'),
    'shelbycounty': Provider(name='Shelby County Trustee', filename='Shelby County Trustee Document Index.csv', schema='document', shell=False, maturity='tested'),
    'simmons': Provider(name='Simmons Bank', filename='Simmons Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'simplisafe': Provider(name='SimpliSafe', filename='SimpliSafe Document Index.csv', schema='document', shell=False, maturity='tested'),
    'smud': Provider(name='SMUD', filename='SMUD Document Index.csv', schema='document', shell=False, maturity='tested'),
    'sonic': Provider(name='Sonic', filename='Sonic Document Index.csv', schema='document', shell=False, maturity='tested'),
    'sparkassepc': Provider(name='Sparkasse Pforzheim Calw', filename='Sparkasse Pforzheim Calw Document Index.csv', schema='document', shell=False, maturity='tested'),
    'spectrum': Provider(name='Spectrum', filename='Spectrum Document Index.csv', schema='document', shell=False, maturity='tested'),
    'starlink': Provider(name='Starlink', filename='Starlink Document Index.csv', schema='document', shell=False, maturity='tested'),
    'statefarm': Provider(name='State Farm', filename='State Farm Document Index.csv', schema='document', shell=False, maturity='tested'),
    'strike': Provider(name='Strike', filename='Strike Document Index.csv', schema='document', shell=False, maturity='tested'),
    'stripe': Provider(name='Stripe', filename='Stripe Document Index.csv', schema='document', shell=False, maturity='untested'),
    'target': Provider(name='Target', filename='Target Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'tmobile': Provider(name='T-Mobile', filename='T-Mobile Document Index.csv', schema='document', shell=False, maturity='tested'),
    'traderepublic': Provider(name='Trade Republic', filename='Trade Republic Document Index.csv', schema='document', shell=False, maturity='untested'),
    'treasurydirect': Provider(name='TreasuryDirect', filename='TreasuryDirect Document Index.csv', schema='document', shell=False, maturity='tested'),
    'tsp': Provider(name='TSP', filename='TSP Document Index.csv', schema='document', shell=False, maturity='tested'),
    'tualatin': Provider(name='Tualatin Water', filename='Tualatin Water Document Index.csv', schema='document', shell=False, maturity='tested'),
    'uber': Provider(name='Uber', filename='Uber Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'ubiquiti': Provider(name='Ubiquiti', filename='Ubiquiti Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ukg': Provider(name='UKG', filename='UKG Document Index.csv', schema='document', shell=False, maturity='tested'),
    'united': Provider(name='United', filename='United Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ups': Provider(name='UPS', filename='UPS Document Index.csv', schema='document', shell=False, maturity='tested'),
    'usaa': Provider(name='USAA', filename='USAA Document Index.csv', schema='document', shell=False, maturity='tested'),
    'usbank': Provider(name='U.S. Bank', filename='U.S. Bank Document Index.csv', schema='document', shell=False, maturity='tested'),
    'vanguard': Provider(name='Vanguard', filename='Vanguard Document Index.csv', schema='account', shell=False, maturity='tested'),
    'venmo': Provider(name='Venmo', filename='Venmo Document Index.csv', schema='document', shell=False, maturity='tested'),
    'verizon': Provider(name='Verizon', filename='Verizon Document Index.csv', schema='document', shell=False, maturity='tested'),
    'verizonmobile': Provider(name='Verizon Mobile', filename='Verizon Mobile Document Index.csv', schema='document', shell=False, maturity='tested'),
    'walmart': Provider(name='Walmart', filename='Walmart Receipt Index.csv', schema='receipt', shell=False, maturity='tested'),
    'wealthfront': Provider(name='Wealthfront', filename='Wealthfront Document Index.csv', schema='document', shell=False, maturity='tested'),
    'wellsfargo': Provider(name='Wells Fargo', filename='Wells Fargo Document Index.csv', schema='document', shell=False, maturity='tested'),
    'ziply': Provider(name='Ziply Fiber', filename='Ziply Fiber Document Index.csv', schema='document', shell=False, maturity='tested'),
}

CATALOG_BY_FILENAME: dict[str, str] = {
    provider.filename: slug for slug, provider in CATALOG.items()
}


def get_provider(slug: str) -> Provider | None:
    """Return the catalog Provider for an exact slug, or None."""
    return CATALOG.get(slug)


def slug_for_filename(filename: str) -> str | None:
    """Return the exact provider slug for a resolved index filename, or None."""
    return CATALOG_BY_FILENAME.get(filename)
