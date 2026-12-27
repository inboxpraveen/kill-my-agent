"""The obvious agent. It works, until something goes wrong at the wrong moment.

python -m attack python examples/naive.py
"""

import json
import os
import urllib.request

refund = {
    "reference": os.environ["KMA_JOB_ID"],
    "order_id": os.environ["KMA_ORDER_ID"],
    "amount_cents": int(os.environ["KMA_AMOUNT_CENTS"]),
}
request = urllib.request.Request(
    os.environ["KMA_PROVIDER_URL"] + "/payouts", json.dumps(refund).encode(), {"Content-Type": "application/json"}
)
with urllib.request.urlopen(request, timeout=5) as answer:
    json.load(answer)

with open(os.environ["KMA_RESULT_FILE"], "w") as result:
    result.write("PAID")
