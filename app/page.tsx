import Link from "next/link";

const DEMO_URL = process.env.NEXT_PUBLIC_DEMO_SITE_URL || "/demo/index.html";

export default function Home() {
  return (
    <main className="mx-auto flex min-h-screen max-w-3xl flex-col justify-center px-6 py-20">
      <p className="text-sm font-medium uppercase tracking-widest text-accent-dark">
        AI Support Widget
      </p>
      <h1 className="mt-3 font-display text-4xl text-ink sm:text-5xl">
        An AI support agent for your website, trained on your own docs.
      </h1>
      <p className="mt-5 text-lg text-muted">
        Sign up, upload your documents or point us at a URL, and paste a single
        script tag. Visitors get instant, grounded answers; anything the bot
        can&apos;t answer is handed off to you with their email.
      </p>

      <div className="mt-8 flex flex-wrap gap-3">
        <Link
          href="/login"
          className="rounded-md bg-primary px-5 py-3 text-sm font-medium text-white hover:bg-primary-light"
        >
          Sign in / create account
        </Link>
        <a
          href={DEMO_URL}
          className="rounded-md border border-line px-5 py-3 text-sm font-medium text-ink hover:border-primary"
        >
          Try the live demo bakery site
        </a>
      </div>

      <pre className="mt-10 overflow-x-auto rounded-lg border border-line bg-surface p-4 text-sm text-ink">
        {`<script src="https://your-app.example/widget.js"\n        data-business-id="YOUR_BUSINESS_ID"></script>`}
      </pre>
    </main>
  );
}
