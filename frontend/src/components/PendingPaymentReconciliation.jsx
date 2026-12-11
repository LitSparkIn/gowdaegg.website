import { useState } from "react";
import { toast } from "sonner";
import api from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";

const formatDateTime = (value) => value
  ? new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" })
  : "—";

export default function PendingPaymentReconciliation({ onPaymentConfirmed }) {
  const [open, setOpen] = useState(false);
  const [attempts, setAttempts] = useState([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [checking, setChecking] = useState(null);

  const loadAttempts = async () => {
    setLoading(true);
    setLoadError(false);
    try {
      const { data } = await api.get("/payments/icici/pending");
      setAttempts(data.attempts);
    } catch {
      setLoadError(true);
    } finally {
      setLoading(false);
    }
  };

  const recheck = async (attempt) => {
    const shop = attempt.shop_name || attempt.shop_id;
    if (!window.confirm(`Recheck ₹${Number(attempt.amount).toFixed(2)} for ${shop} with ICICI? The balance will update if the bank verifies the payment.`)) return;
    setChecking(attempt.id);
    try {
      const { data } = await api.post(`/payments/icici/pending/${encodeURIComponent(attempt.id)}/recheck`);
      if (data.status === "SUCCESS") {
        toast.success("Payment confirmed and recorded");
        onPaymentConfirmed();
      } else if (data.status === "FAILED") {
        toast.error("ICICI reports that the payment failed");
      } else {
        toast.info("Payment is still pending verification");
      }
    } catch (error) {
      toast.error(error.response?.data?.detail || "Could not recheck the payment");
    } finally {
      await loadAttempts();
      setChecking(null);
    }
  };

  return (
    <>
      <Button variant="outline" size="sm" onClick={() => { setOpen(true); loadAttempts(); }}>
        Reconcile Pending Payments
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-5xl">
          <DialogHeader>
            <DialogTitle>Reconcile Pending Payments</DialogTitle>
            <DialogDescription>
              Pending QR attempts generated in the last 48 hours. All times are IST.
            </DialogDescription>
          </DialogHeader>
          {loading ? <p>Loading pending payments…</p> : loadError ? (
            <div className="space-y-2">
              <p>Could not load pending payments.</p>
              <Button variant="outline" onClick={loadAttempts}>Retry</Button>
            </div>
          ) : attempts.length === 0 ? <p>No pending payments in the last 48 hours.</p> : (
            <div className="max-h-[60vh] overflow-auto">
              <table className="w-full text-left text-sm">
                <thead>
                  <tr>
                    {["Shop", "Amount", "Merchant reference", "Created", "Expires", "Last checked"].map((label) => (
                      <th key={label} className="p-2">{label}</th>
                    ))}
                    <th className="p-2">Action</th>
                  </tr>
                </thead>
                <tbody>
                  {attempts.map((attempt) => (
                    <tr key={attempt.id} className="border-t">
                      <td className="p-2">{attempt.shop_name || attempt.shop_id}</td>
                      <td className="p-2">₹{Number(attempt.amount).toFixed(2)}</td>
                      <td className="p-2 break-all">{attempt.merchant_transaction_id}</td>
                      <td className="p-2">{formatDateTime(attempt.created_at)}</td>
                      <td className="p-2">{formatDateTime(attempt.expires_at)}</td>
                      <td className="p-2">{formatDateTime(attempt.last_status_checked_at)}</td>
                      <td className="p-2">
                        <Button size="sm" variant="outline" disabled={checking !== null} onClick={() => recheck(attempt)}>
                          {checking === attempt.id ? "Checking…" : "Recheck"}
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
