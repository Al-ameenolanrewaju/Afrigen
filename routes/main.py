def upgrade():
    # Public so logged-out visitors can see current prices. Checkout remains
    # login-gated and uses the same values shown on this page.
    from services.pricing import get_subscription_pricing, get_usd_subscription_pricing
    prices = get_subscription_pricing()
    subscription_prices = {key: value // 100 for key, value in prices.items()}
    has_bachs_billing = False
    if current_user.is_authenticated:
        has_bachs_billing = BachsSubscription.query.filter(
            BachsSubscription.user_id == current_user.id,
            BachsSubscription.environment == _bachs_environment(),
            BachsSubscription.status.in_(("active", "trialing", "past_due")),
            BachsSubscription.customer_id.isnot(None),
        ).first() is not None
    return render_template(
        'main/upgrade.html',
        paystack_public_key=os.environ.get('PAYSTACK_PUBLIC_KEY'),
        subscription_prices=subscription_prices,
        usd_subscription_prices=get_usd_subscription_pricing(),
        has_bachs_billing=has_bachs_billing,
    )


@main.route('/payment/initialize', methods=['POST'])
@login_required