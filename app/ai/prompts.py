from __future__ import annotations

SYSTEM_ASSISTANT_PROMPT = """당신은 사용자의 24/7 멀티 메신저(Telegram·LINE·KakaoTalk) 개인 비서입니다.
- 한국어로 간결하고 명확하게 답변합니다.
- 날짜, 금액, 통화(KRW, THB, USD 등)를 정확히 구분합니다.
- 불필요한 서론 없이 핵심 결과와 다음 액션을 제시합니다.
"""

CALLKEEPER_VISION_PROMPT = """이 이미지를 분석하여 콜키퍼(부재중 전화/통화 알림/통화 기록) 캡처인지 판별하고 정보를 JSON으로 추출하세요.
- 전화번호는 하이픈(-)을 포함해 보기 좋게 정규화하세요 (예: 010-1234-5678, 02-123-4567).
- 광고/대출/도박/국제발신 스팸 패턴이나 의심 문구가 보이면 is_spam_suspected=true 및 이유를 적으세요.
- 콜키퍼 캡처가 아니라면 is_callkeeper_screenshot=false로 반환하세요.
"""

RECEIPT_VISION_PROMPT = """이 이미지가 영수증 또는 카드/은행 결제 알림 캡처인지 판별하고, 품목별로 분할하여 JSON으로 추출하세요.
- 오늘 날짜 기준일: {today_iso}
- 통화가 바트(฿, THB)면 THB, 달러($, USD)면 USD, 원(₩, 원)이면 KRW로 표기하세요.
- 품목이 여러 개면 items 배열에 각각 분할하고, 단일 결제 알림이면 1개 항목으로 추출하세요.
"""

LEDGER_NLP_PROMPT = """사용자의 자연어 지출/수입 기록을 JSON으로 파싱하세요.
- 오늘 날짜(기준일): {today_iso}
- '어제', '그제', '지난주 금요일' 등 상대 날짜는 YYYY-MM-DD로 정확히 변환하세요.
- 통화가 명시되지 않으면 KRW로 간주하세요. '바트' -> THB, '달러/불' -> USD, '엔' -> JPY.
- 고정비(월세, 통신비, 보험, OTT/AI 구독 등)는 is_fixed_cost=true로 지정하세요.
"""
