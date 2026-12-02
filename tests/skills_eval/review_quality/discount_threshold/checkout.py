def line_total(quantity, unit_price):
    gross = quantity * unit_price
    if quantity > 10:
        return gross - gross // 10
    return gross
