import { Clock3, History, LoaderCircle, RefreshCw, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { bursaryApi, type BursaryPaymentAttemptHistory, type BursaryPaymentInstallment } from "@/features/bursary/api";

const dateTime = (value: string | null) => value
  ? new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value))
  : "Time unavailable";

export default function PaymentAttemptsDialog({ applicationId, installment, onClose }: {
  applicationId: number;
  installment: BursaryPaymentInstallment;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [history, setHistory] = useState<BursaryPaymentAttemptHistory | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const title = installment.kind === "deposit" ? "Deposit" : `Installment ${installment.sequence}`;

  useEffect(() => {
    const element = dialog.current;
    const previousFocus = document.activeElement;
    element?.showModal();
    return () => {
      element?.close();
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) previousFocus.focus();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setHistory(null);
    void bursaryApi.getPaymentAttempts(applicationId, installment.id, controller.signal)
      .then((data) => { if (!controller.signal.aborted) setHistory(data); })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "Could not load payment attempts.");
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [applicationId, installment.id, revision]);

  return <dialog ref={dialog} aria-labelledby="payment-attempts-title" aria-describedby="payment-attempts-description"
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}
    className="m-auto max-h-[85dvh] w-[calc(100%-2rem)] max-w-2xl overflow-y-auto rounded-2xl border border-[#E1D6C8] bg-[#FFFDFA] p-0 text-[#332D27] shadow-2xl backdrop:bg-black/50">
    <div>
      <header className="sticky top-0 z-10 flex items-start justify-between gap-4 border-b border-[#E8DED2] bg-[#FFFDFA] px-6 py-5">
        <div><p className="text-xs font-bold uppercase tracking-wider text-[#756B61]">{title}</p>
          <h2 id="payment-attempts-title" className="mt-1 flex items-center gap-2 text-xl font-bold"><History size={20} /> Payment attempts</h2>
          <p id="payment-attempts-description" className="mt-2 text-xs text-[#756B61]">Payment activity from Stripe. Times shown in {Intl.DateTimeFormat().resolvedOptions().timeZone}.</p>
        </div>
        <button type="button" onClick={onClose} aria-label="Close payment attempts" className="rounded-lg p-2 hover:bg-[#F3EBE1] focus-visible:outline-primary-600"><X size={20} /></button>
      </header>
      <div className="p-6" aria-busy={loading}>
        {loading && <p role="status" className="flex items-center justify-center gap-2 py-12 text-sm text-[#756B61]"><LoaderCircle size={20} className="animate-spin" /> Loading payment attempts…</p>}
        {error && <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800">{error}</div>}
        {history && <>
          {history.invoice_number && <p className="mb-4 text-sm">Invoice <strong>{history.invoice_number}</strong><span className="ml-2 capitalize text-[#756B61]">{history.invoice_status.replaceAll("_", " ")}</span></p>}
          <div className="mb-6 flex items-start gap-3 rounded-xl border border-[#E1D6C8] bg-[#F3EBE1] p-4">
            <Clock3 size={19} className="mt-0.5 shrink-0" />
            <div><p className="text-sm font-bold">{history.next_payment_attempt ? "Next payment attempt" : "No upcoming retry reported by Stripe"}</p>
              {history.next_payment_attempt && <p className="mt-1 text-sm">{dateTime(history.next_payment_attempt)}</p>}
            </div>
          </div>
          {history.notice && <p className="rounded-xl border border-[#E8DED2] p-5 text-sm text-[#756B61]">{history.notice}</p>}
          {history.attempts.length > 0 && <ol className="space-y-3" aria-label="Payment attempt history">
            {history.attempts.map((attempt) => <li key={attempt.id} className="rounded-xl border border-[#E8DED2] bg-white p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <time dateTime={attempt.created_at ?? undefined} className="text-sm font-semibold">{dateTime(attempt.created_at)}</time>
                <span className={`rounded-full px-3 py-1 text-xs font-bold capitalize ${attempt.status === "succeeded" ? "bg-emerald-50 text-emerald-800" : attempt.status === "failed" ? "bg-red-50 text-red-800" : "bg-amber-50 text-amber-800"}`}>{attempt.status}</span>
              </div>
              <p className="mt-2 text-sm font-bold">{new Intl.NumberFormat("en-GB", { style: "currency", currency: attempt.currency }).format(Number(attempt.amount))}</p>
              <p className="mt-2 break-words text-sm leading-relaxed text-[#756B61]">{attempt.message}</p>
              {attempt.failure_code && <p className="mt-2 break-words text-xs text-[#756B61]">Reason: {attempt.failure_code.replaceAll("_", " ")}</p>}
            </li>)}
          </ol>}
          {history.truncated && <p className="mt-4 text-sm text-amber-800">This history is partial. Open Stripe to review all payment attempts.</p>}
        </>}
      </div>
      <footer className="flex flex-wrap items-center justify-between gap-3 border-t border-[#E8DED2] px-6 py-4">
        <p className="max-w-sm text-xs text-[#756B61]">This log shows payment attempts, not email delivery confirmations.</p>
        <button type="button" disabled={loading} onClick={() => setRevision((value) => value + 1)} className="inline-flex items-center gap-2 rounded-lg border border-[#D4C6B5] bg-white px-3 py-2 text-xs font-bold hover:bg-[#F3EBE1] disabled:opacity-50"><RefreshCw size={14} /> Refresh</button>
      </footer>
    </div>
  </dialog>;
}
