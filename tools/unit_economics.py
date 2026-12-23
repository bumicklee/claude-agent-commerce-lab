"""손익 계산기(7부 7-1). 수수료와 차익으로 고정비를 넘으려면 공동구매가 몇 건 필요한지 계산한다.

    python tools/unit_economics.py                              예시 숫자로
    python tools/unit_economics.py --pools 40 --fee-bps 300     숫자를 바꿔서
    python tools/unit_economics.py --help                       바꿀 수 있는 숫자

주의
- 기본값은 모두 계산 방법을 보여 주기 위한 예시 숫자다. 시장 조사나 실제 계약에서 나온 값이 아니다.
- 이 계산은 수익을 약속하지 않는다. 결제대행 수수료율, 환불 비율, 모델 비용, 고정비는 자기 계약서와 청구서의 숫자로 바꿔 넣어야 한다.
- 세금(부가세, 법인세)과 정산 주기에 따른 자금 부담은 넣지 않았다. 세무와 회계는 전문가에게 확인한다. 이 도구는 세무 자문이 아니다.
- 금액은 원 단위 정수로만 계산한다(비율은 만분율, 나눗셈은 버림).
"""

from __future__ import annotations

import argparse
import sys


def won(amount: int) -> str:
    return f"{amount:,}원"


def per_pool(*, quantity: int, unit_price: int, fee_bps: int, spread_per_unit: int, pg_bps: int, refund_bps: int, model_cost: int) -> dict[str, int]:
    """공동구매 1건의 손익. 모두 원 단위 정수."""
    gmv = quantity * unit_price
    kept = gmv - gmv * refund_bps // 10_000           # 환불되지 않고 남는 거래액
    fee = kept * fee_bps // 10_000                    # 플랫폼 수수료(공급자 정산액에서 뗀다)
    spread = spread_per_unit * quantity * (10_000 - refund_bps) // 10_000  # 후발 참여로 생긴 차익
    pg_cost = gmv * pg_bps // 10_000                  # 결제대행 수수료. 환불해도 돌려받지 못한다고 보수적으로 잡는다
    revenue = fee + spread
    margin = revenue - pg_cost - model_cost
    return {"gmv": gmv, "kept": kept, "fee": fee, "spread": spread, "revenue": revenue, "pg_cost": pg_cost, "model_cost": model_cost, "margin": margin}


def main() -> int:
    parser = argparse.ArgumentParser(description="손익 계산기(예시 숫자)")
    parser.add_argument("--pools", type=int, default=30, help="한 달에 성사되는 공동구매 수(예시 30)")
    parser.add_argument("--quantity", type=int, default=120, help="공동구매 1건의 평균 수량(예시 120)")
    parser.add_argument("--unit-price", type=int, default=24_000, help="평균 구매 단가, 원(예시 24,000)")
    parser.add_argument("--fee-bps", type=int, default=350, help="플랫폼 수수료율, 만분율(예시 350 = 3.5%%)")
    parser.add_argument("--spread-per-unit", type=int, default=100, help="개당 평균 차익, 원(예시 100. 후발 참여가 없으면 0)")
    parser.add_argument("--pg-bps", type=int, default=300, help="결제대행 수수료율, 만분율(예시 300 = 3.0%%. 자기 계약서의 값을 넣는다)")
    parser.add_argument("--refund-bps", type=int, default=200, help="거래액 가운데 환불되는 비율, 만분율(예시 200 = 2%%)")
    parser.add_argument("--model-cost", type=int, default=500, help="공동구매 1건의 모델 호출 비용, 원(예시 500)")
    parser.add_argument("--fixed", type=int, default=3_000_000, help="한 달 고정비, 원(예시 3,000,000: 서버, 도구, 최소한의 운영 시간)")
    args = parser.parse_args()
    for name in ("pools", "quantity", "unit_price", "fee_bps", "spread_per_unit", "pg_bps", "refund_bps", "model_cost", "fixed"):
        if getattr(args, name) < 0:
            print("음수는 넣을 수 없습니다.", file=sys.stderr)
            return 2
    if args.fee_bps > 3000 or args.pg_bps > 3000 or args.refund_bps > 10_000:
        print("비율이 범위를 벗어났습니다(수수료율과 결제대행 수수료율은 3000 이하, 환불 비율은 10000 이하).", file=sys.stderr)
        return 2

    one = per_pool(quantity=args.quantity, unit_price=args.unit_price, fee_bps=args.fee_bps, spread_per_unit=args.spread_per_unit, pg_bps=args.pg_bps, refund_bps=args.refund_bps, model_cost=args.model_cost)
    month = {key: value * args.pools for key, value in one.items()}
    profit = month["margin"] - args.fixed

    print("손익 계산기: 아래 숫자는 계산 방법을 보여 주는 예시입니다. 수익을 약속하지 않습니다.")
    print()
    print("공동구매 1건")
    print(f"  거래액            {won(one['gmv']):>16}   = 수량 {args.quantity}개 × 단가 {won(args.unit_price)}")
    print(f"  수수료            {won(one['fee']):>16}   = 환불을 뺀 거래액 {won(one['kept'])} × {args.fee_bps / 100:.2f}%")
    print(f"  차익              {won(one['spread']):>16}   = 개당 {won(args.spread_per_unit)}")
    print(f"  결제대행 수수료   {won(-one['pg_cost']):>16}   = 거래액 × {args.pg_bps / 100:.2f}%")
    print(f"  모델 비용         {won(-one['model_cost']):>16}")
    print(f"  건당 남는 돈      {won(one['margin']):>16}")
    print()
    print(f"한 달({args.pools}건)")
    print(f"  거래액            {won(month['gmv']):>16}")
    print(f"  매출(수수료+차익) {won(month['revenue']):>16}")
    print(f"  변동비            {won(-(month['pg_cost'] + month['model_cost'])):>16}")
    print(f"  고정비            {won(-args.fixed):>16}")
    print(f"  남는 돈           {won(profit):>16}")
    print()
    if one["margin"] <= 0:
        print("건당 남는 돈이 0 이하입니다. 건수를 늘려도 고정비를 넘지 못합니다.")
        print("수수료율이 결제대행 수수료율보다 낮지 않은지, 구매자가 낸 돈 전체에 결제대행 수수료가 붙는다는 점을 넣었는지 보세요.")
    else:
        need = -(-args.fixed // one["margin"])  # 올림
        print(f"손익분기: 한 달에 {need}건(건당 남는 돈 {won(one['margin'])}으로 고정비 {won(args.fixed)}을 넘는 건수)")
        print(f"지금 넣은 {args.pools}건은 손익분기보다 {abs(args.pools - need)}건 {'많습니다' if args.pools >= need else '적습니다'}.")
    print()
    print("넣지 않은 것: 세금, 정산 주기에 따른 자금 부담, 분쟁 처리 시간, 고객 응대, 마케팅 비용, 결제대행사의 월 기본료.")
    print("세무와 회계는 전문가에게 확인하세요. 이 도구는 세무 자문이 아닙니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
