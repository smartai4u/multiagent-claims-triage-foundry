# Underwriting Rules - Property & Auto Claims (synthetic)

These rules are used by the Anomaly & Coverage Agent. Each rule has a stable ID that
claim assessments must cite. All content is synthetic and for demonstration only.

## UW-01 Early policy claim
Claims filed within 7 days of policy inception must be flagged for review regardless of
amount. Losses this close to the start of cover are a known indicator of a pre-existing
loss or a policy bought in anticipation of a claim. Action: route to investigator.

## UW-02 Claim amount near policy limit
Claim amounts within 2% of the policy limit (98% of limit or higher) warrant an
investigator review. Claimants who know their limit sometimes inflate a claim to match it.
Action: route to investigator.

## UW-03 Peril not covered
The claim type must be listed in the policy's covered perils. Homeowners policies cover
water_damage, fire, theft and wind. Earthquake and external flood require a separate rider.
A claim for an uncovered peril is a probable denial and needs adjuster and investigator review
before the claimant is contacted. Action: route to investigator.

## UW-04 Loss outside the active policy period
The loss date must fall between active_from and active_to (inclusive). If the loss date is
missing, the report date is used for a provisional check, and documentation must be requested.
A loss outside the period is a probable denial. Action: route to investigator.

## UW-05 Claim amount exceeds policy limit
A claim amount above the policy limit cannot be paid in full. The excess must be explained
to the claimant. Action: route to investigator.

## UW-06 Repeat same-peril claim within 12 months
A second claim for the same peril on the same policy within 12 months of a previous claim
needs investigator review, even when each claim is small on its own. Repeated water damage
can point to an unrepaired defect (for example, the same pipe) or to staged losses.
Action: route to investigator and reference the earlier claim in the briefing.

## UW-07 Auto-approval threshold
A claim may be auto-approved only if it passes intake validation, has no coverage or anomaly
flags, and the claim amount is $10,000 or less. Clean claims above $10,000 go to an adjuster
or investigator for manual review.

## UW-08 Incomplete or invalid submissions
A claim with missing required fields, unreadable dates, a zero or non-numeric amount, or an
invalid policy number cannot be assessed. Action: request more documentation from the
claimant before any coverage decision is made.
