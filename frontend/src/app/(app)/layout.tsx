import { AppShell } from "@/components/shell";
import { AppSessionHydrator } from "@/components/providers";
import { RequireAuth } from "@/components/require-auth";
import { getServerSession } from "@/lib/server-auth";

// Authenticated, per-user pages gated at request time.
export const dynamic = "force-dynamic";

export default async function DashboardLayout({ children }: { children: React.ReactNode }) {
  const initialMe = await getServerSession();

  return (
    <AppSessionHydrator initialMe={initialMe}>
      <AppShell>
        <RequireAuth>{children}</RequireAuth>
      </AppShell>
    </AppSessionHydrator>
  );
}
