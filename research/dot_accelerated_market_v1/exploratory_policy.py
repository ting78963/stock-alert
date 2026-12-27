"Planning uses only already observed D0 proxy and signal price, never the future close."""
def management_action(age,qty,entry,recognition,entry_shares,add_shares):
    if age==1 and entry is not None and recognition is not None and entry<recognition:
        return 'BUY',add_shares,'D1 exploratory add: D0 proxy below signal price'
    if age==2:
        return 'SELL',min(entry_shares,qty),'D2 reduce or exit'
    if age>=3:
        return 'SELL',qty,'D3 exit'
    return 'SKIP',0,'hold'
