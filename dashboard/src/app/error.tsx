"use client";

export default function Error({ reset }: { error: Error; reset: () => void }) {
  return (
    <div role="alert" className="max-w-prose rounded-2xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-900">
      <p className="font-semibold">Something went wrong on this page.</p>
      <p className="mb-3">The Conduit API may be down or restarting.</p>
      <button
        onClick={reset}
        className="rounded-full bg-rose-800 px-4 py-1.5 font-semibold text-white hover:bg-rose-900"
      >
        Try again
      </button>
    </div>
  );
}
