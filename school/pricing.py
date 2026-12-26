"""狐友付费套餐与折扣计算。只算钱，不碰支付和数据库。

规则（圈主 2026-12-06 定）：
- 标准 4 档：月付 28 元/31 天；季付 68 元/93 天；半年付 128 元/186 天；年付 188 元/372 天。
- 仅标准年付享受多份折扣：1 份原价；2 份 9 折；3 份及以上 8 折（封顶）。
- 年付每份赠送 28 元平台模型额度，额度不打折，按份足额发放。
- 无收益扶持 2 档：月付 5 元/31 天；年付 60 元/372 天；无折扣、无赠送。
- 其余套餐一律无折扣。
- 份数 = 圈子数 × 年数；金额用「分」，赠送额度也用「分」表示（结算时 ×100 转万分之一元）。
"""

PLANS = {
    'month': {'label': '月付', 'price_fen': 2800, 'days': 31, 'credit_fen': 0,
              'discounted': False, 'support': False},
    'quarter': {'label': '季付', 'price_fen': 6800, 'days': 93, 'credit_fen': 0,
                'discounted': False, 'support': False},
    'half': {'label': '半年付', 'price_fen': 12800, 'days': 186, 'credit_fen': 0,
             'discounted': False, 'support': False},
    'year': {'label': '年付', 'price_fen': 18800, 'days': 372, 'credit_fen': 2800,
             'discounted': True, 'support': False},
    'support_month': {'label': '无收益扶持月付', 'price_fen': 500, 'days': 31,
                      'credit_fen': 0, 'discounted': False, 'support': True},
    'support_year': {'label': '无收益扶持年付', 'price_fen': 6000, 'days': 372,
                     'credit_fen': 0, 'discounted': False, 'support': True},
}

MAX_YEARS = 5
YEAR_DAYS = 372
RETIRED_PLANS = {'trial_year', 'trial_early'}
RETIRED_MESSAGE = '体验期特价年付已取消，请选择正常年付或其他套餐'


def plan_info(key):
    key = str(key or '')
    if key in RETIRED_PLANS:
        raise ValueError(RETIRED_MESSAGE)
    if key not in PLANS:
        raise ValueError('套餐无效')
    return PLANS[key]


def discount_percent(plan, units):
    if not plan.get('discounted'):
        return 100
    if units <= 1:
        return 100
    if units == 2:
        return 90
    return 80


def quote(plan, circles, years=1):
    p = plan_info(plan)
    try:
        circles = int(circles)
        years = int(years)
    except (TypeError, ValueError):
        raise ValueError('购买数量无效')
    if circles < 1:
        raise ValueError('至少选一个圈子')
    if years < 1 or years > MAX_YEARS:
        raise ValueError('续费年限需在 1 到 %d 年之间' % MAX_YEARS)
    units = circles * years
    subtotal = p['price_fen'] * units
    percent = discount_percent(p, units)
    total = subtotal * percent // 100
    credit_fen = p['credit_fen'] * units
    return {
        'plan': plan,
        'label': p['label'],
        'circles': circles,
        'years': years,
        'units': units,
        'price_fen': p['price_fen'],
        'days': p['days'],
        'subtotal_fen': subtotal,
        'discount_percent': percent,
        'total_fen': total,
        'credit_fen': credit_fen,
        'support': bool(p.get('support')),
        'formula': formula_text(p, units, percent, total, credit_fen),
    }


def formula_text(p, units, percent, total, credit_fen):
    base = '%d 元 × %d 份' % (p['price_fen'] // 100, units)
    if percent == 100:
        text = base + ' = %.2f 元' % (total / 100.0)
        if not p.get('discounted'):
            text += '（该套餐无折扣）'
    else:
        text = base + ' × %.1f = %.2f 元' % (percent / 100.0, total / 100.0)
    if credit_fen:
        text += '；赠送模型额度 %d 元' % (credit_fen // 100)
    return text
