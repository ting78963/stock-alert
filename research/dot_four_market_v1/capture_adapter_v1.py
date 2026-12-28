"""Optional integration adapter for a separately authorized premarket sender.
No network calls of its own. It preserves the sender's success/failure contract.
"""
from governance_v1 import utcnow

def record_delivery(*,archive,day,card,generated_at,published_at,source_ref,version,target=None):
    """Call only with the original card after the existing sender confirms success.
    The sender supplies actual build/send clocks; missing target stays UNKNOWN.
    """
    return archive.brief(day=day,flex=card,generated_at=generated_at,published_at=published_at,
                         source_ref=source_ref,version=version,target=target)

def capture_delivery(*,build,send,archive,day,source_ref,version,target_of,clock=utcnow,on_error):
    card=build()
    generated=clock()
    result=send(card)
    if result is False:return result
    published=clock()
    try:
        target=target_of(card)
        archive.brief(day=day,flex=card,generated_at=generated,published_at=published,
                      source_ref=source_ref,version=version,target=target)
    except Exception as exc:
        # Never resend a successfully delivered card. Log type only, never payload.
        on_error(type(exc).__name__)
    return result
