"""The bounds of a job's limits: a submission's own, and the API's defaults.

Imports nothing, so the settings read them without the API's models.
"""

# One week. A longer job is a mistake more often than a plan.
MAX_TIMEOUT_SECONDS = 7 * 24 * 3600
# The largest token budget the jobs table holds.
MAX_TOKEN_BUDGET = 2**63 - 1
