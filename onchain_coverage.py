"""Coverage wording for POST /onchain-x402/address.

The subgraph totals are already labelled a lower bound. Some real settlements
can still be missing from the index, including payments to Graph Advocate.
The cause of those gaps is not confirmed, so this note does not name one.
"""

COVERAGE = (
    "x402 settlements this subgraph attributes to a facilitator path only. "
    "USDC that reached the address any other way is not counted, so treat "
    "totals as a lower bound; for a complete count read Base USDC Transfer "
    "logs to the address. Some settlements can be missing from this index, "
    "including payments to Graph Advocate, so a missing row is not proof "
    "that a payment did not happen."
)
