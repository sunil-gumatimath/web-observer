import { redirect } from "next/navigation";
import { requireSession } from "@/lib/server-auth";

export default async function ChangesPage() {
	await requireSession();
	redirect("/alerts");
}
