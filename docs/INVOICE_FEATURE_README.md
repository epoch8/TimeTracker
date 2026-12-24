# Invoice Generation Feature - TimeTracker

## Overview

The Invoice Generation feature completes the billing workflow in TimeTracker: turn tracked time, expenses, and project costs into drafts, issue them, send them (email / Peppol / SDI), and track payment — with EN 16931-friendly line amounts and optional multi-entity seller/buyer details.

## Features

### Core invoice management
- **Two-step create** — **New invoice** opens step 1 at `/invoices/new` (`/invoices/create` redirects there with `project_id` / `client_id`): client, **Who bills whom**, period, projects, hours layout, expenses & costs, then **Create draft**
- **Draft page** — Hours lines with the time entries under each; edit lines in place; **Non-billable** / **×** per entry; expenses and project costs blocks; **Before you issue**; **Mark as issued**
- **Statuses** — Draft, **Issued**, Sent, Paid, Overdue, Cancelled (list filter for Issued)
- **Cancel and reissue** — Correct menu for issued/sent/overdue invoices without payments, and for those paid in full from a [prepayment](PAYMENT_TRACKING.md#paying-invoices) and without a credit note; or only cancel to return hours/costs to unbilled
- **Unique numbering** — Entity format (`{YYYY}` / `{YY}` / `{MM}` / `{DD}` / `{SEQ}`) or Settings; taken numbers refuse save with **Use next free**
- **Per-invoice currency** — Create/edit Currency select; defaults from the client's last invoice, else the currency of the selected projects or of the client, else Settings; amounts in another currency are [converted](#invoices-in-another-currency)

### Time, expenses, and costs
- **Show hours as** — One line per entry, by task, by person, by task and person, one line per project, or don't add hours; **Line description** template (`{date}`, `{project}`, `{task}`, `{person}`, `{note}`)
- **invoice_time_links** — Each billed entry is linked once to the line that bills it (prepaid-only coverage links without a line); edit/delete of linked entries is refused
- **Rates** — Per entry: user override → project override → project rate → client default
- **Expenses & project costs on step 1** — Period expenses/costs of selected projects, **Show costs as**, create draft bills the ticked ones; draft has Expenses and Project costs blocks
- **Project Invoices page** — `/projects/<id>/invoices` with New Invoice pre-filled for that project

### Legal entities and templates
- **Seller legal entities** (`billing_entities` module) — Admin → Legal entities; invoice **From / Currency / Pay to**; entity defaults; invoice numbering by series with a printed number (see [Legal entities](LEGAL_ENTITIES.md))
- **Client legal entities** (`client_entities` module) — Client **Legal entities** card; invoice **Bill to** with buyer snapshot on the PDF (see [Legal entities](LEGAL_ENTITIES.md))
- **Invoice templates** — Admin → **Invoice templates**: **HTML templates** (Jinja + WeasyPrint) and **Visual layout** (Konva designer). Settings (and each entity) pick the default; Visual remains default until changed

### Financial & delivery
- Tax (header and per-line), discounts, line ordering
- Payment tracking (incl. Stripe / Mollie / PayPal)
- PDF export, email, Peppol/UBL, Factur-X/ZUGFeRD, XRechnung, FatturaPA/SDI
- Credit notes; reminder policies and recurring invoices — see [Invoice reminders and recurring](features/INVOICE_REMINDERS_AND_RECURRING.md)

## User interface

### Invoice list (`/invoices`)
Summary cards, filters (including **Issued**), export, bulk actions. Shared table also used on the project Invoices page.

### Step 1 (`/invoices/new`, `/invoices/<id>/step-1`)
Client, Who bills whom (From, Currency, Pay to, Bill to when modules are on), issue/due date, VAT, period (Last month / This month / Custom / All unbilled), projects with unbilled hours, **Show hours as** / **Line description**, expenses & costs, **Before you create**, then **Create draft** (or save on an existing draft's step 1). Summary refreshes via `POST /invoices/step-1/summary` without writing anything but exchange rates fetched from the bank.

### Draft invoice (`/invoices/<id>`, also `/invoices/<id>/edit`)
Header as printed (changed in step 1); hours lines with entries underneath; **Add to matching lines** for new period entries; Other items (lines typed in, with VAT, discount, position and, with the Inventory module, a stock item and warehouse in the line menu) and goods (a project's goods are moved onto the invoice with **Add selected**, **More actions → Add goods** adds a good of the invoice); expenses and project costs (old costs without a line are linked to the line that bills them); Notes/Terms; Preview PDF; **Mark as issued**; **More actions** for the full page (`?view=full`: email/Peppol/approval/payments) and Duplicate.

### Issued invoice: what can still change (`/invoices/<id>/edit`)
Lines and amounts read-only; due date, notes and terms; Duplicate, Export CSV, and Cancel and reissue or a credit note on the invoice page (`?correct=reissue`, `?correct=credit` open them).

Hours are added from step 1 (by period and projects) and the draft page; the old Generate from Time page and edit form are gone. API: `POST /api/v1/invoices/from-time-entries`, `POST /api/v1/invoices/{id}/generate-from-time` with optional `hours_layout` and `line_template`.

## Workflow

1. **Invoices → New invoice** — Complete step 1 and create the draft (or open a project's **Invoices → New Invoice**).
2. **Review the draft** — Adjust lines/entries, expenses, costs; fix anything listed under Before you issue.
3. **Mark as issued** — Locks lines/amounts and marks linked time as billed; then send (email / Peppol / SDI) or record payment.
4. **Corrections** — **Cancel and reissue** (copy to a new draft) or only cancel; use a credit note once there are payments. A full credit note has every line, extra good, expense and discount of the invoice, for the same total. A cancelled invoice, or one that already has a credit note (a draft too), can only be credited for a fixed amount.

## API (REST v1)

See [REST API — Invoices](api/REST_API.md#invoices-credit-notes-and-payments). Highlights:

- Create/update drafts; `currency_code` on list/detail
- `POST .../from-time-entries`, `POST .../{id}/generate-from-time` (`hours_layout`, `line_template`)
- `PUT .../{id}/items`; cancel/`DELETE` refuses invoices with payments (409)
- Linked time entries: edit/delete → 409 with invoice number; bulk skips `already_invoiced`

## Integration points

- **Projects / clients** — Rates, currency defaults, prepaid plans, legal entities
- **Time tracking** — Billable finished entries; badges **Billed** / **On draft** / **Non-billable** / **Marked paid**
- **Expenses & project costs** — Shared Expense categories; recurring costs
- **Settings / modules** — `invoices`, `billing_entities`, `client_entities`; Invoice Defaults (default template, VAT, terms)

## Configuration

- **Currency** — Global setting plus per-invoice (and Pay to account) currency
- **Rounding** — Entry hours rounded to 2 places before line totals
- **Number format** — Settings, or the legal entity's number series: the number is given when the invoice is issued, and **Printed as** is what the client sees ([Legal entities](LEGAL_ENTITIES.md#invoice-numbering))
- **Default template** — Settings → Invoice Defaults; entity override when `billing_entities` is on

## Exchange rates

**Admin → Exchange rates** (admin role or the `manage_settings` permission) lists rates by date. Invoices use the rate of their date.

- A rate is how much of the second currency one unit of the first one costs: `1 USD = 0.92 EUR`. It works in both directions, and the list shows both.
- A pair has one rate a day. Saving another one, or one that differs by more than 10% from the nearest rate within 30 days, asks for a confirmation. A future date and a code that is not a currency are refused. Changes of entered rates are kept in the audit log; rates that a report fetched from a bank are not.
- When a rate is missing, nothing is converted: amounts are never taken one to one.
- **Rates of a central bank** are off by default. Enter the code of a bank listed at [frankfurter.dev](https://frankfurter.dev), for example `ECB`, and missing rates are fetched from it when they are needed; **Fetch from the bank** gets the rate of one day. Only currency codes, the bank and the date, or the first and last date of a report, are sent. An entered rate always wins over the rate of the bank.
- On a day off of the bank its last rate applies, up to 7 days back, and the list says which day it is from. For the first three days such a rate is used but not saved, because the bank may still publish one. If the bank should still publish a rate for today, or the source does not answer, enter the rate by hand.

## One total for several currencies

The invoice list, the payment list, **Reports** and the project report show one total when their amounts are in several currencies, with the amount per currency below it. **Total in** chooses its currency; without a choice it is the one of **Settings → currency**. The Excel exports of the two lists and of the project report have the same totals.

- **Rate** — Each amount is converted at the exchange rate of its own date and rounded to the cent: an invoice at its issue date, a payment at its payment date, hours at the day they were worked. A date still to come uses the rate of today. A rate changed for one invoice only is not used here.
- **No rate for a date** — There is no total then, because it would leave out money. The page lists the missing currencies and dates; an administrator can open one of them and enter the rate, or choose a central bank.
- **Rates of a central bank** — When one is chosen, missing rates are fetched for the whole period at once, with one or two requests per currency. They are saved, so the next opening asks nothing.
- **Hours** of a project without a currency, whose client has none either, count in the currency of **Settings**. Choose the currency of such clients, also when their earlier invoices were in another one.
- With amounts in one currency nothing changes and no rate is looked for.

## Invoices in another currency

A project agreed in USD can be billed in EUR: hours, expenses and project costs in another currency than the invoice are converted at the exchange rate of the invoice's date. This needs a currency on the project or its client; while both are empty, amounts are billed as they are, as before.

- **Rounding** — The hourly rate is converted and rounded to the cent, then multiplied by the hours: 10 h at 100 USD and `1 USD = 0.92 EUR` are 10 × 92.00 = 920.00 EUR. Each expense and each cost is converted on its own. Line amounts are rounded before they are added, so the total is the sum of the printed lines. This applies to every invoice of a project or client with a currency, so a total can differ by a few cents from an invoice made before.
- **The rate** is shown in step 1, on the draft and on the PDF, with its date. Only rates that the invoice uses are printed. **Change** in step 1 enters another one for this invoice only. An expense keeps its own currency and amount; the invoice shows what it is billed as.
- **No rate for the date** — The invoice is not created and step 1 shows a field to enter the rate. The same goes for hours without a currency (a client's default rate when the client has none): step 1 says which client or project needs one.
- **Another currency or date for a draft** (step 1 or the API) — Hours, costs and expenses are converted again from their own amounts. Prices and discounts typed by hand are multiplied by the rate for another currency, and stay for another date. An entered rate stays for another date, and counts the other way round when the draft takes the currency on its other side. Goods are not converted.
- **Two people on one draft** — A change of currency or date, new hours, expenses or costs are saved only if the draft is still as it was when its rates were looked for. Otherwise nothing is saved and a message asks to open it again.
- **A central bank that does not answer** — After a failure it is asked again in half a minute. That it has no rate for a day is remembered for 10 minutes. **Fetch from the bank** always asks, and a rate entered by hand works at once.
- **A rate corrected in Exchange rates** does not change invoices by itself. The draft page says so and offers to use it.
- **An expense on a draft** that is changed or deleted changes the total of the draft, also when no currency is set.
- **Issued invoices** never change. A reissue starts with the rate of the invoice it replaces.
- **HTML templates** get `invoice.expenses` in the currency of the invoice, and its exchange rates as `rate_lines`: `rate.text` (`1 EUR = 1.087 USD`) and `rate.day`, which is empty for a rate entered by hand. The Visual layout prints the rates under the total.

## Recurring invoices, reminders, and e-invoicing

- [Invoice reminders and recurring](features/INVOICE_REMINDERS_AND_RECURRING.md)
- [Peppol e-invoicing](admin/configuration/PEPPOL_EINVOICING.md) · [FatturaPA / SDI](admin/configuration/FATTURAPA_SDI.md)
- [Payment tracking](PAYMENT_TRACKING.md) · [Invoice expenses](INVOICE_EXPENSES.md) · [Project costs](features/PROJECT_COSTS_FEATURE.md)

## Troubleshooting

1. **Number already taken** — Use **Use next free** or pick another `{SEQ}`
2. **Entry missing from step 1** — Must be billable, finished, not already linked, and on a selected project (or client without project when allowed)
3. **Cannot edit a time entry** — It is on an invoice (draft or issued); remove it from the draft or cancel/reissue first
4. **Cannot cancel** — Invoice has payments; use Correct → Credit note

## Support

- In-app help and tooltips
- [REST API](api/REST_API.md) · [MCP sidecar](integrations/MCP.md)
- GitHub Issues / Discussions
