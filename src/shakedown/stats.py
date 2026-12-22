"""The two small pieces of statistics the diagnosis rests on."""
from math import comb, sqrt


def fisher_greater(fail_a, n_a, fail_b, n_b):
    """One-sided Fisher exact p-value: does A fail more often than B?"""
    total_fail = fail_a + fail_b
    denominator = comb(n_a + n_b, total_fail)
    return sum(
        comb(n_a, k) * comb(n_b, total_fail - k)
        for k in range(fail_a, min(n_a, total_fail) + 1)
        if total_fail - k <= n_b
    ) / denominator


def wilson(fails, n, z=1.96):
    """95% confidence interval for a failure rate."""
    if n == 0:
        return 0.0, 1.0
    p = fails / n
    centre = p + z * z / (2 * n)
    spread = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    scale = 1 + z * z / n
    return max(0.0, (centre - spread) / scale), min(1.0, (centre + spread) / scale)
