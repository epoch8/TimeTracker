# Payment Tracking Feature

## Overview

The Payment Tracking feature provides comprehensive payment management capabilities for invoices in the TimeTracker application. It allows users to record, track, and manage payments received against invoices, including support for partial payments, multiple payment methods, payment gateways, and detailed payment history.

## Features

### Core Functionality

- **Payment Recording**: Record payments against invoices with detailed information
- **Multiple Payment Methods**: Support for various payment methods (bank transfer, cash, check, credit card, PayPal, Stripe, etc.)
- **Payment Status Tracking**: Track payment status (completed, pending, failed, refunded)
- **Partial Payments**: Support for multiple partial payments against a single invoice
- **Payment Gateway Integration**: Track gateway transaction IDs and processing fees
- **Payment History**: View complete payment history for each invoice
- **Filtering and Search**: Filter payments by status, method, date range, and invoice
- **Payment Statistics**: View payment statistics and analytics

### Payment Model Fields

The Payment model includes the following fields:

| Field | Type | Description |
|-------|------|-------------|
| id | Integer | Primary key |
| invoice_id | Integer | Foreign key to invoice |
| amount | Decimal(10,2) | Payment amount |
| currency | String(3) | Currency code (e.g., EUR, USD) |
| payment_date | Date | Date payment was received |
| method | String(50) | Payment method |
| reference | String(100) | Transaction reference or check number |
| notes | Text | Additional payment notes |
| status | String(20) | Payment status (completed, pending, failed, refunded) |
| received_by | Integer | User who recorded the payment |
| gateway_transaction_id | String(255) | Payment gateway transaction ID |
| gateway_fee | Decimal(10,2) | Gateway processing fee |
| net_amount | Decimal(10,2) | Net amount after fees |
| created_at | DateTime | Payment record creation timestamp |
| updated_at | DateTime | Last update timestamp |

## Usage

### Recording a Payment

1. Navigate to **Payments** → **Record Payment** or click **Record Payment** on an invoice
2. Select the invoice (if not pre-selected)
3. Enter payment details:
   - **Amount**: Payment amount received
   - **Currency**: Always the currency of the invoice, see [Payments in another currency](#payments-in-another-currency)
   - **Payment Date**: Date payment was received
   - **Payment Method**: Select from available methods
   - **Status**: Payment status (default: completed)
   - **Reference**: Transaction ID, check number, etc.
   - **Gateway Transaction ID**: For payment gateway transactions
   - **Gateway Fee**: Processing fee charged by gateway
   - **Notes**: Additional information
   - **Record the extra as a prepayment**: With the Prepayments module, see [When the client pays too much](#when-the-client-pays-too-much)
4. Click **Record Payment**

### Viewing Payments

#### Payment List View

Navigate to **Payments** to see all payments. The list view includes:

- Summary cards showing:
  - Total number of payments
  - Total payment amount
  - Completed payments count and amount
  - Total gateway fees
  - With payments in several currencies, one amount per currency and above them a total in the currency chosen under **Total in**, see [One total for several currencies](INVOICE_FEATURE_README.md#one-total-for-several-currencies)
- Filterable table with:
  - Payment ID
  - Invoice number (clickable)
  - Amount and currency
  - Payment date
  - Payment method
  - Status badge
  - Actions (View, Edit)

#### Individual Payment View

Click on a payment to view detailed information including:

- Payment amount and status
- Payment date and method
- Reference and transaction IDs
- Gateway fee and net amount
- Received by information
- Related invoice details
- Creation and update timestamps
- Notes

### Editing a Payment

1. Navigate to the payment detail view
2. Click **Edit Payment**
3. Update the desired fields
4. Click **Update Payment**

**Note**: Editing a payment will automatically update the invoice's payment status and outstanding amount.

### Deleting a Payment

1. Navigate to the payment detail view
2. Click **Delete Payment**
3. Confirm the deletion

**Note**: Deleting a payment will automatically adjust the invoice's payment status and outstanding amount.

### Filtering Payments

Use the filters on the payment list page to narrow down results:

- **Status**: Filter by payment status
- **Payment Method**: Filter by payment method
- **Date Range**: Filter by payment date range (from/to)
- **Invoice**: View payments for a specific invoice

### Invoice Integration

#### Payment History on Invoice

Each invoice view now includes a Payment History section showing:

- List of all payments made against the invoice
- Payment date, amount, method, reference, and status
- Total amount paid
- Outstanding amount
- Quick link to add new payment

#### Payment Status on Invoice

Invoices display:

- **Total Amount**: Invoice total
- **Amount Paid**: Sum of completed payments, or the amount recorded with **Mark as paid**
- **Outstanding Amount**: Remaining balance, less issued credit notes. A draft credit note does not count. Earlier versions counted it: after the update, open the drafts that your clients already have (listed at `/credit-notes/`) and press **Issue**, or their amounts are owed again
- **Payment Status**: Badge showing payment status (unpaid, partially paid, fully paid, overpaid)

A payment recorded after **Mark as paid** is part of the marked amount: it is not counted twice, and the invoice stays paid in full even if the payment is smaller. Refunding it takes its amount off again and reopens the invoice.

#### Payments in another currency

Amounts are never converted, so a payment counts only in the currency of its invoice. Either correct the invoice into the other currency and check its prices, or record the amount in the invoice currency and mention the original one in the notes.

When a payment provider has already taken the money in another currency, the payment is kept as **pending** and marked "Other currency, not counted". Enter its amount in the invoice currency to count it. To refund it later, use your account at the provider, then change its status to **refunded**.

A draft invoice with completed payments keeps its currency. Delete the payments or set them to pending first.

## Prepayments

The optional **Prepayments** module (Admin → Modules, Finance) records money that a client pays before there are invoices, and pays the invoices from it. It is off after an update. Recording needs the `manage_payments` permission, and a user with limited access sees only the clients and projects assigned to them.

### Recording money

The client page has a **Prepayment** card. **Record prepayment** starts one for **all projects** of the client or for **one project**, in a currency that the client is billed in: the [currency](BUDGET_ALERTS_AND_FORECASTING.md#currency-of-a-budget) of the client or of the project. Fill it in first when it is empty. After that:

- **Record money received** adds more money, **Record refund** is for what went back to the client. The application does not transfer any money.
- **Edit** in **History** corrects or deletes a record. A prepayment without records disappears.
- The same amount with the same date and reference is recorded twice only after **Save anyway**.

While there is money left in the prepayment for all projects, the client cannot get one for a single project in the same currency, and the other way round. The card offers only what can get money now. A prepayment also cannot be combined with the prepaid hours that a client gets every month (**Monthly Prepaid Hours** in the form of the client).

### Money in another currency

Open **The money was in another currency** and enter the amount and its currency, then one of:

- the **rate**: for `1 USD = 2.5857 GEL` choose USD and enter `2.5857`. GEL 25,857 for a prepayment in USD is then USD 10,000;
- the **amount** in the currency of the prepayment, for example from the bank statement: the rate follows from both amounts;
- neither: the [rate of the day](INVOICE_FEATURE_README.md#exchange-rates) is used. It is looked up again when you correct the date or the currency before saving.

The rate or the amount that is calculated is filled in, and saved only after you check it and save again. This also shows a rate that was entered the wrong way round.

The record keeps the original amount and the rate as you entered it. Later changes of exchange rates do not change it. To correct the original amount, empty the amount in the currency of the prepayment: it is calculated again at the rate of the record, for you to check.

### What is left

- **Left for the client** is money received, less money returned, less payments of invoices made from the prepayment. The card shows each of them, and **History** lists them by day; an invoice is named there only for users who can open it. What is left cannot go below zero: a refund, a correction or a deletion that would take more is refused.
- **After unbilled work (estimate)** also takes off the drafts for which this prepayment is chosen, and the finished billable hours that no invoice bills yet, at the [rates of the invoice](BUDGET_ALERTS_AND_FORECASTING.md) and without tax. It may be below zero. Hours of a project are taken off once: from the prepayment for this project while there is money in it, otherwise from the one for all projects if the client has it. A draft for which no prepayment is chosen, and the hours on it, are not taken off. Hours at a rate in another currency and hours without a rate are listed below it and are not in it. Users who cannot see all projects of the client do not see the estimate.

### Paying invoices

**Use prepayment** under the total of a draft decides whether the invoice is paid from the prepayment, and shows how much it takes, how much stays and what the client still has to pay. The money is taken once, when the invoice is **issued or sent**, and never more than is left. An invoice that is covered in full becomes **paid** at once.

- A new draft has it chosen already when the client has a prepayment with money left in the currency of the invoice. This includes invoices made from hours in one click and recurring invoices.
- A prepayment is for work. A draft with expenses, costs or goods is not chosen by itself, and adding them to a chosen draft takes the choice off: choose it again if the client agreed to it.
- A prepayment **for one project** pays only invoices that bill nothing but this project, and it is used before the one for all projects. A draft that bills this project and other work says so under **Before you issue**.
- An invoice is paid from **one** prepayment. When there is not enough money in it, the client pays the rest, or you record more money in the same prepayment and use **Pay from prepayment** on the issued invoice.
- The invoice has to be in the currency of the prepayment. For another currency the draft shows a hint, and the prepayment is chosen when you change the currency of the draft to its own.
- Whoever issues the invoice needs access to the client or to the project, the same as for choosing the prepayment. Without it the invoice is not issued until **Do not use** is chosen or somebody with access issues it.
- When the invoice does not fit any more at the moment of issuing, for example because its currency was changed, it is **not issued** and the message says why. A recurring invoice then stays a draft.

On an issued invoice, users with `manage_payments` and access to the client, and to the project that the prepayment is for, have:

- **Pay from prepayment**, for example when the client sent more money later. The PDF keeps the amounts of the day the invoice was issued.
- **Return to prepayment**: the client owes the invoice again, and its PDF no longer mentions the prepayment.

**Cancelling** an invoice gives the money back, also with **Correct**: the new draft is paid from the prepayment again when it is issued. This also works for an invoice that is paid because the prepayment covered it in full, but not when the client paid a part of it or the invoice has a credit note: use another credit note then. A **credit note** gives back what is now paid too much, up to what was taken from the prepayment. Neither **Return to prepayment** nor cancelling is possible when a later invoice was paid from the same prepayment, because that invoice says how much was left. Create a credit note then, or correct the amount on the next invoice: on its draft, **Other items** → **Add item** with quantity 1 and a price below zero.

Switch the module off, and invoices are no longer paid from prepayments. Cancelling still gives the money back.

### When the client pays too much

Tick **Record the extra as a prepayment** when you record the payment. The invoice gets what it still needs, and the rest is recorded as money received on the same day, with the number of the invoice as the reference. It goes to the prepayment that this invoice can be paid from, even when nothing is left in it, and the message says for which project it is. If the client has none, a new one for all projects is started. For 1,500 paid on an invoice of 1,200 these are a payment of 1,200 and a prepayment of 300.

- An amount that was only **marked as paid** by hand does not count: the payment that comes later is not an extra.
- When the extra cannot be recorded, for example because the client has no currency yet or gets prepaid hours every month, nothing is saved and the message says why.
- Without the tick, the invoice is overpaid as before. A payment that is recorded already is not divided: correct its amount, and record the rest on the client page. This is also the way for payments from the API and from bank reconciliation.
- Deleting the payment leaves the prepayment as it is. Delete that record on the client page too, or enter only what the invoice needs when you record the payment again.

The option needs the `manage_payments` permission and access to the client, and to the project when the money goes to a prepayment for one. Without this access nothing is saved.

### Documents and reports

- **PDF of the invoice.** Under the total it shows what was already paid or credited, what was paid from the prepayment, the amount due and what is left in the prepayment. These are the amounts of the day the invoice was issued: a PDF made again later is the same. A draft and an invoice without a prepayment do not have these lines. Your own HTML template needs the [variables](PDF_LAYOUT_CUSTOMIZATION.md#prepayment-variables).
- **Email.** Sending a draft that is paid from a prepayment issues it first, also when the email then fails. The email asks for what is still to pay on that day, or says that there is nothing to pay.
- **Reports.** The money of a prepayment is received once, when it comes in. The payments page, its Excel file, Analytics and the payments on the Reports page do not count it again when an invoice is paid from it; the list and the file still show such payments, marked **From prepayment**; the list says **Returned to prepayment** when the money was given back. The Reports page has **Prepayments received** for the last 30 days, for users with `manage_payments` who can see all projects. In the profit of a project, a payment from a prepayment is revenue.
- **QuickBooks** gets only the payment that the client made for the invoice. The invoice stays open there by the amount paid from the prepayment: settle it in QuickBooks with the advance you recorded.

### What the client sees

In the [client portal](CLIENT_PORTAL.md#prepayment) the section **Prepayment** lists the money received and returned and the invoices paid from it, with what is left. The **reference** of a record is shown there, the **internal note** is not, and neither is the estimate after unbilled work. The section is open unless you close it: see [Choosing what a client sees](CLIENT_PORTAL.md#choosing-what-a-client-sees).

### What a prepayment protects

These hold with the module off too:

- A client or a project with a prepayment can be archived, but not deleted. Such a project cannot be moved to another client, and the currency of both cannot be changed.
- A legal entity that paid or received a prepayment can be archived, but not deleted.
- A payment made from a prepayment cannot be edited, deleted or refunded by hand, also in bulk and through the API (409 `prepayment_draw`).
- The database cannot be downgraded to the version before prepayments while there are any, and not to the version before invoices were paid from them once this was done.

## Payment Methods

Supported payment methods include:

- Bank Transfer
- Cash
- Check
- Credit Card
- Debit Card
- PayPal (hosted checkout + refunds)
- Stripe (hosted checkout + refunds)
- Mollie (hosted checkout + refunds)
- Wire Transfer
- Other

## Payment Statuses

### Completed
Payment has been successfully received and processed.

### Pending
Payment is awaiting confirmation or processing.

### Failed
Payment attempt failed or was declined.

### Refunded
Payment was refunded to the customer. Stripe, Mollie, and PayPal checkout flows support gateway refunds that update payment status and invoice amounts paid; the `payment.refunded` webhook is emitted when a refund completes.

## API Endpoints

### List Payments
```
GET /payments
```
Query parameters:
- `status`: Filter by status
- `method`: Filter by payment method
- `date_from`: Filter by start date
- `date_to`: Filter by end date
- `invoice_id`: Filter by invoice

### View Payment
```
GET /payments/<payment_id>
```

### Create Payment
```
GET /payments/create
POST /payments/create
```

Form data:
- `invoice_id` (required)
- `amount` (required)
- `currency`
- `payment_date` (required)
- `method`
- `reference`
- `status`
- `gateway_transaction_id`
- `gateway_fee`
- `notes`
- `extra_to_prepayment`: `1` for [the extra as a prepayment](#when-the-client-pays-too-much)

### Edit Payment
```
GET /payments/<payment_id>/edit
POST /payments/<payment_id>/edit
```

### Delete Payment
```
POST /payments/<payment_id>/delete
```

### Payment Statistics
```
GET /api/payments/stats
```
Query parameters:
- `date_from`: Start date for statistics
- `date_to`: End date for statistics

Returns JSON with:
- Total payments count and amount
- Total fees and net amount
- Breakdown by payment method
- Breakdown by status
- Monthly statistics
- `by_currency`, for the totals and in each breakdown item: the same amounts for each currency code. With several currencies, the single numbers next to it (`total_amount`, `total_fees`, `total_net`, `amount`) are `null`

## Database Schema

### Payments Table

```sql
CREATE TABLE payments (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    amount NUMERIC(10, 2) NOT NULL,
    currency VARCHAR(3),
    payment_date DATE NOT NULL,
    method VARCHAR(50),
    reference VARCHAR(100),
    notes TEXT,
    status VARCHAR(20) NOT NULL DEFAULT 'completed',
    received_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    gateway_transaction_id VARCHAR(255),
    gateway_fee NUMERIC(10, 2),
    net_amount NUMERIC(10, 2),
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE INDEX ix_payments_invoice_id ON payments(invoice_id);
CREATE INDEX ix_payments_payment_date ON payments(payment_date);
CREATE INDEX ix_payments_status ON payments(status);
CREATE INDEX ix_payments_received_by ON payments(received_by);
```

## Migration

The payment tracking feature includes an Alembic migration (`035_enhance_payments_table.py`) that:

1. Creates the payments table if it doesn't exist
2. Adds enhanced tracking fields (status, received_by, gateway fields)
3. Creates necessary indexes for performance
4. Sets up foreign key relationships

To apply the migration:

```bash
# Using Alembic
alembic upgrade head

# Or using Flask-Migrate
flask db upgrade
```

## Best Practices

### Recording Payments

1. **Record payments promptly**: Keep payment records up-to-date
2. **Use reference numbers**: Always include transaction IDs or check numbers
3. **Document gateway fees**: Record processing fees for accurate accounting
4. **Add notes**: Include any relevant context or special circumstances
5. **Verify amounts**: Double-check payment amounts match actual receipts

### Payment Status Management

1. **Pending payments**: Use for payments awaiting clearance
2. **Failed payments**: Record failed attempts for tracking
3. **Refunds**: Prefer the gateway refund action (Stripe/Mollie/PayPal) so status and invoice balances stay consistent; for manual refunds, set status to refunded
4. **Partial payments**: Record each payment separately for clear audit trail

### Security and Permissions

1. Regular users can only manage payments for their own invoices
2. Admins can manage all payments
3. Payment deletion adjusts invoice status automatically
4. All payment actions are logged with user information

## Troubleshooting

### Payment Not Updating Invoice Status

- Ensure payment status is set to "completed"
- Verify invoice ID is correct
- Check that payment amount is valid
- Refresh the invoice page to see updates

### Gateway Fee Not Calculating

- Ensure gateway fee field is populated
- Payment model automatically calculates net amount
- Call `calculate_net_amount()` method if needed

### Missing Payment Methods

- Payment methods can be customized in the route handler
- Add new methods to the dropdown in create/edit templates
- Methods are stored as strings in the database

## Testing

The payment tracking feature includes comprehensive tests:

### Unit Tests (`tests/test_payment_model.py`)
- Payment model creation and validation
- Net amount calculation
- Payment-invoice relationships
- Payment-user relationships
- Multiple payments per invoice
- Status handling

### Route Tests (`tests/test_payment_routes.py`)
- All CRUD operations
- Access control and permissions
- Filtering and searching
- Invalid input handling
- Payment statistics API

### Smoke Tests (`tests/test_payment_smoke.py`)
- Basic functionality verification
- Template existence
- Database schema
- End-to-end workflow
- Integration with invoices

Run tests with:

```bash
# All payment tests
pytest tests/test_payment*.py

# Specific test file
pytest tests/test_payment_model.py -v

# Smoke tests only
pytest tests/test_payment_smoke.py -v
```

## Overdue invoices vs payment reminders

Past-due **invoice status and notifications** (daily job → mark `overdue`, staff email, client portal ping) are implemented. That is **not** multi-step dunning or payment-collection reminders. Details: [Invoice reminders and recurring](features/INVOICE_REMINDERS_AND_RECURRING.md).

**Recurring invoices** (generate draft invoices on a schedule) are separate from **recurring payments** (automatic charge processing), which is not implemented here.

## Future Enhancements

Potential improvements for future versions:

1. **Multi-step payment reminders / dunning**: Offset-based schedules (`InvoiceReminderSchedule` exists unused)
2. **Payment Plans**: Support for installment payment schedules
3. **Recurring Payments**: Automatic payment processing for recurring invoices
4. **Payment Export**: Export payment history to CSV/Excel
5. **Payment Reconciliation**: Bank statement matching and reconciliation
6. **Multi-Currency**: Enhanced multi-currency support with exchange rates
7. **Payment Gateway Integration**: Direct integration with payment processors
8. **Payment Notifications**: Email notifications for payment receipt
9. **Payment Reports**: Advanced reporting and analytics
10. **Bulk Payment Import**: Import payments from CSV/Excel

## Related Features

- **Invoices**: Core invoicing functionality
- **Overdue & recurring**: [Invoice reminders and recurring](features/INVOICE_REMINDERS_AND_RECURRING.md)
- **Clients**: Client management and billing
- **Reports**: Financial reporting including payment analytics
- **Analytics**: Payment trends and statistics

## Support

For issues or questions about payment tracking:

1. Check this documentation
2. Review the test files for usage examples
3. Check the application logs for error messages
4. Consult the TimeTracker documentation

## Changelog

### Version 1.0 (2025-10-27)

Initial release of Payment Tracking feature:

- Complete payment CRUD operations
- Multiple payment methods support
- Payment status tracking
- Gateway integration support
- Payment filtering and search
- Invoice integration
- Comprehensive test coverage
- Full documentation
