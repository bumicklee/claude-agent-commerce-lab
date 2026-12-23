"""담합 신호 탐지. SQL 집계로 찾고, 판단은 사람이 한다.

신호는 증거가 아니다. 검토 대기함에 올려 운영자가 보게 하는 것까지가 이 코드의 일이다.
- 같은 가격의 반복: 두 공급자의 마지막 제안이 ±0.2% 안에서 같았던 공동구매가 30일 안에 3건 이상
- 들러리 견적: 3곳 이상이 견적을 낸 공동구매에서, 마감 6시간 안에 낸 마지막 제안이 최저가보다 25% 이상 높았던 일이 30일 안에 2번 이상
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from moa import clock
from moa.db.core import Conn, all_

WINDOW_DAYS = 30
SAME_PRICE_PERMILLE = 2
SAME_PRICE_MIN_POOLS = 3
COVER_MIN_BIDDERS = 3
COVER_PERCENT = 125
COVER_HOURS = 6
COVER_MIN_COUNT = 2

FINALS = """
finals AS (
    SELECT DISTINCT ON (o.rfq_id) o.pool_id, o.seller_org_id, o.unit_price, o.created_at, p.sku_id, p.deadline_at
    FROM negotiation_offers o JOIN pools p ON p.id = o.pool_id
    WHERE o.sender_type <> 'ORCHESTRATOR' AND o.created_at >= %(since)s AND o.unit_price > 0 AND NOT o.is_substitute
    ORDER BY o.rfq_id, o.seq DESC
)
"""

SAME_PRICE_SQL = f"""
WITH {FINALS},
pairs AS (
    SELECT a.sku_id, a.seller_org_id AS seller_a, b.seller_org_id AS seller_b, a.pool_id
    FROM finals a JOIN finals b ON a.pool_id = b.pool_id AND a.seller_org_id < b.seller_org_id
    WHERE abs(a.unit_price - b.unit_price) * 1000 <= %(permille)s * LEAST(a.unit_price, b.unit_price)
)
SELECT sku_id, seller_a, seller_b, count(*)::int AS pools, array_agg(pool_id ORDER BY pool_id) AS pool_ids
FROM pairs GROUP BY sku_id, seller_a, seller_b HAVING count(*) >= %(min_pools)s
ORDER BY sku_id, seller_a, seller_b
"""

COVER_SQL = f"""
WITH {FINALS},
stats AS (SELECT pool_id, min(unit_price) AS low, count(*) AS bidders FROM finals GROUP BY pool_id)
SELECT f.sku_id, f.seller_org_id, count(*)::int AS times, array_agg(f.pool_id ORDER BY f.pool_id) AS pool_ids
FROM finals f JOIN stats s USING (pool_id)
WHERE s.bidders >= %(min_bidders)s AND f.unit_price * 100 >= s.low * %(percent)s
  AND f.created_at >= f.deadline_at - make_interval(hours => %(hours)s)
GROUP BY f.sku_id, f.seller_org_id HAVING count(*) >= %(min_count)s
ORDER BY f.sku_id, f.seller_org_id
"""


def scan(conn: Conn) -> list[dict[str, Any]]:
    """지금 시각을 기준으로 지난 30일의 신호를 찾는다."""
    since = clock.now() - timedelta(days=WINDOW_DAYS)
    signals: list[dict[str, Any]] = []
    for row in all_(conn, SAME_PRICE_SQL, {"since": since, "permille": SAME_PRICE_PERMILLE, "min_pools": SAME_PRICE_MIN_POOLS}):
        signals.append({
            "code": "IDENTICAL_PRICE_PATTERN",
            "sku_id": row["sku_id"],
            "seller_org_ids": [row["seller_a"], row["seller_b"]],
            "pool_ids": row["pool_ids"],
            "count": row["pools"],
        })
    for row in all_(conn, COVER_SQL, {"since": since, "min_bidders": COVER_MIN_BIDDERS, "percent": COVER_PERCENT, "hours": COVER_HOURS, "min_count": COVER_MIN_COUNT}):
        signals.append({
            "code": "COVER_BID_PATTERN",
            "sku_id": row["sku_id"],
            "seller_org_ids": [row["seller_org_id"]],
            "pool_ids": row["pool_ids"],
            "count": row["times"],
        })
    return signals
