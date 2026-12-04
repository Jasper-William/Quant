from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR

ZERO = Decimal(0)
ONE = Decimal(1)
BP = Decimal(10000)


def amount(value):
    if isinstance(value,bool):
        raise ValueError('数值参数不可为布尔值')
    try:
        result=Decimal(str(value))
    except InvalidOperation:
        raise ValueError('无效数值参数') from None
    if not result.is_finite():
        raise ValueError('数值参数必须有限')
    return result


def floor_step(value,step):
    return (value/step).to_integral_value(rounding=ROUND_FLOOR)*step


@dataclass(frozen=True)
class Costs:
    buy_fee_bps: Decimal = Decimal(10)
    sell_fee_bps: Decimal = Decimal(10)
    buy_slippage_bps: Decimal = Decimal(5)
    sell_slippage_bps: Decimal = Decimal(5)
    quantity_step: Decimal = Decimal('0.00001')
    price_tick: Decimal = Decimal('0.01')
    min_notional: Decimal = Decimal(10)
    delay_seconds: int = 0
    source: str = 'research_assumption'

    def __post_init__(self):
        fields=('buy_fee_bps','sell_fee_bps','buy_slippage_bps','sell_slippage_bps',
                'quantity_step','price_tick','min_notional')
        for field in fields:
            object.__setattr__(self,field,amount(getattr(self,field)))
        if (any(not ZERO<=getattr(self,field)<BP for field in fields[:4])
                or self.quantity_step<=0 or self.price_tick<=0 or self.min_notional<0
                or type(self.delay_seconds) is not int or self.delay_seconds<0
                or not self.source.strip()):
            raise ValueError('费率、精度、最小订单或延迟无效')

    def fee(self,side):
        return (self.buy_fee_bps if side=='BUY' else self.sell_fee_bps)/BP

    def side_price(self,side,reference):
        if side not in ('BUY','SELL') or reference<=0:
            raise ValueError('无效方向或参考价格')
        if side=='BUY':
            raw=reference*(ONE+self.buy_slippage_bps/BP)
            return (raw/self.price_tick).to_integral_value(rounding=ROUND_CEILING)*self.price_tick
        return floor_step(reference*(ONE-self.sell_slippage_bps/BP),self.price_tick)

    def break_even(self,reference=None):
        if reference is None:
            buy=ONE+self.buy_slippage_bps/BP
            sell=ONE-self.sell_slippage_bps/BP
        else:
            buy=self.side_price('BUY',reference)/reference
            required=reference*buy*(ONE+self.fee('BUY'))/(ONE-self.fee('SELL'))
            cash_price=(required/self.price_tick).to_integral_value(rounding=ROUND_CEILING)*self.price_tick
            return cash_price/(reference*(ONE-self.sell_slippage_bps/BP))-ONE
        if sell<=0:
            return None
        return buy*(ONE+self.fee('BUY'))/(sell*(ONE-self.fee('SELL')))-ONE

    def simulate(self,side,reference,quantity,quote=None):
        quantity=floor_step(quantity,self.quantity_step)
        price=self.side_price(side,reference if quote is None else quote)
        value=price*quantity
        if quantity<=0 or price<=0 or value<self.min_notional:
            return None
        return Fill(side,reference,price,quantity,value,value*self.fee(side),abs(price-reference)*quantity)


@dataclass(frozen=True)
class Fill:
    side: str
    reference: Decimal
    price: Decimal
    quantity: Decimal
    notional: Decimal
    fee: Decimal
    slippage: Decimal

    @property
    def cash_delta(self):
        return (-self.notional-self.fee) if self.side=='BUY' else self.notional-self.fee
