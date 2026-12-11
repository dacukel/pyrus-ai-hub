# Canonical payment model

This document describes tenant-neutral rules for payment processes. It
contains no customer forms, IDs, totals or acceptance examples.

## Why a canonical layer exists

Pyrus forms may contain several money fields in one task: a total, tax,
discount, planned amount or outstanding balance. Adding every non-empty field
would create a false total. Hub stores every discovered money field as a
component and separately records the field selected as the payment fact.

`payment_facts` is the task-level view. `payment_fact_components` preserves the
field-level explanation, including whether a component was included and why.
The legacy field sum is not a payment metric.

## Role resolution

The role is selected from the normalized field name or an administrator-
reviewed tenant mapping. It is never selected by position, maximum value or
the first non-empty field.

Typical roles are:

`PAYMENT_TOTAL`, `VAT_AMOUNT`, `PAID_AMOUNT`, `OUTSTANDING_AMOUNT`,
`ADVANCE_AMOUNT`, `REFUND_AMOUNT`, `BUDGET_AMOUNT`, `TAX_AMOUNT`,
`DISCOUNT_AMOUNT`, `PENALTY_AMOUNT`, `OTHER_MONETARY_VALUE`,
`UNKNOWN_MONETARY_VALUE`.

## Resolution states

- `RESOLVED`: one explicit payment value is supported by configured rules.
- `AMBIGUOUS`: multiple payment-like values remain and source mapping does not
  prove which one is the total.
- `NO_PAYMENT_AMOUNT`: the task contains no supported payment amount.

Every result includes the rule name, selected components, excluded components,
currency and provenance. An ambiguous task remains searchable; it is not
silently dropped.

## Tenant setup

The default repository ships without a tenant field allowlist or form-specific
mapping. After discovery, an administrator reviews the source catalog and
generates or edits the allowlist. Finance, HR and other domain mappings are
configuration for that tenant, not assumptions embedded in the product.

## User-facing tools

The canonical layer feeds the payment register, payment calendar, outstanding
payment view, period comparison, financial export and evidence tools. Each
tool reports the selected date axis and coverage. If a mapping is missing, the
answer is qualified instead of inferred.
