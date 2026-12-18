import { AppShell } from "@/components/shell";
import { RequireAuth } from "@/components/require-auth";
import { requireSession } from "@/lib/server-auth";

// Authenticated, per-user pages gated at request time.
export const dynamic = "force-dynamic";

export default async function DashboardLayout({ children }: { children: React.ReactNode }) {
  await requireSession();

  return (
    <AppShell>
      <RequireAuth>{children}</RequireAuth>
    </AppShell>
  );
}
