"use client";

/** The first screen: what the tool catches, shown with the same price bar the app uses, then sign-in. */
export function Login({ onSignIn }: { onSignIn: () => void }) {
  return (
    <div className="login-page">
      <section className="login-story" aria-labelledby="login-title">
        <div className="login-story-inner">
        <div className="login-brand">EDI price review</div>
        <h1 id="login-title">Every EDI price, checked against ours before the order ships and before it bills.</h1>
        <figure className="login-example" aria-label="Example: a customer's price against ours on one order line">
          <div className="login-line-head">
            <span>PO 4500002468, line 3</span>
            <span>Chicken Wings, 36 CS</span>
          </div>
          <div className="login-ladder" aria-hidden="true">
            <span className="login-label theirs">Their price <strong>$47.39</strong></span>
            <div className="login-bar">
              <div className="login-gap" />
              <span className="login-tick theirs" />
              <span className="login-tick ours" />
            </div>
            <span className="login-label ours">Our price <strong>$47.59</strong></span>
          </div>
          <figcaption>
            <strong>$0.20 per case below our price.</strong> The tariff surcharge from the July notice is missing.
          </figcaption>
        </figure>
        <ul className="login-points">
          <li><strong>Caught early.</strong> Orders are checked as they arrive, again when SAP blocks them, and before
            the billing run.</li>
          <li><strong>Explained.</strong> Each difference comes with its cause and the price sheet, deal letter or
            agreement behind it.</li>
          <li><strong>Your call.</strong> Nothing is approved, invoiced or sent to a customer without a person.</li>
        </ul>
        </div>
      </section>

      <section className="login-panel" aria-labelledby="signin-title">
        <div className="login-panel-inner">
          <h2 id="signin-title">Sign in</h2>
          <p className="muted">Use your company account. You see the customers and the decisions your role allows.</p>
          <button className="login-button" onClick={onSignIn}>Sign in with your company account</button>
          <p className="login-fine small muted">Sales, pricing, accounts receivable and EDI teams. Access is managed by
            your administrator.</p>
        </div>
      </section>
    </div>
  );
}
