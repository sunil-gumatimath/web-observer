"use client";

import React, { useMemo, useState } from "react";
import { cn, SegmentedControl } from "@/components/ui";
import { resolveMarkdownAssetUrl, splitLineSegments } from "@/lib/image-md";

/**
 * GitHub-style before/after diff with intelligent hunking (changes only).
 */

type Row = {
	kind: "equal" | "del" | "add" | "replace";
	left?: string;
	leftNo?: number;
	right?: string;
	rightNo?: number;
};

type DiffItem =
	| { type: "row"; row: Row; index: number }
	| { type: "collapsed"; count: number; startIdx: number; endIdx: number };

const MAX_LINES = 1500;
const CONTEXT_LINES = 3;

function lineLcs(a: string[], b: string[]) {
	const n = a.length;
	const m = b.length;
	const dp: Uint32Array[] = [];
	for (let i = 0; i <= n; i++) dp.push(new Uint32Array(m + 1));
	for (let i = n - 1; i >= 0; i--) {
		for (let j = m - 1; j >= 0; j--) {
			dp[i][j] =
				a[i] === b[j]
					? dp[i + 1][j + 1] + 1
					: Math.max(dp[i + 1][j], dp[i][j + 1]);
		}
	}
	const ops: Array<{ t: "eq" | "del" | "add"; i: number; j: number }> = [];
	let i = 0;
	let j = 0;
	while (i < n && j < m) {
		if (a[i] === b[j]) {
			ops.push({ t: "eq", i, j });
			i++;
			j++;
		} else if (dp[i + 1][j] >= dp[i][j + 1]) {
			ops.push({ t: "del", i, j });
			i++;
		} else {
			ops.push({ t: "add", i, j });
			j++;
		}
	}
	while (i < n) {
		ops.push({ t: "del", i, j });
		i++;
	}
	while (j < m) {
		ops.push({ t: "add", i, j });
		j++;
	}
	return ops;
}

function stripListBullets(text: string): string {
	return text
		.split("\n")
		.map((line) => (line.startsWith("- ") ? line.slice(2) : line))
		.join("\n");
}

function buildRows(before: string, after: string): Row[] {
	const a = before.split("\n");
	const b = after.split("\n");
	const ops = lineLcs(a, b);
	const rows: Row[] = [];
	let k = 0;
	while (k < ops.length) {
		const op = ops[k];
		if (op.t === "eq") {
			rows.push({
				kind: "equal",
				left: a[op.i],
				leftNo: op.i + 1,
				right: b[op.j],
				rightNo: op.j + 1,
			});
			k++;
			continue;
		}
		const dels: number[] = [];
		const adds: number[] = [];
		while (k < ops.length && ops[k].t !== "eq") {
			if (ops[k].t === "del") dels.push(ops[k].i);
			else adds.push(ops[k].j);
			k++;
		}
		const max = Math.max(dels.length, adds.length);
		for (let x = 0; x < max; x++) {
			const hasDel = x < dels.length;
			const hasAdd = x < adds.length;
			if (hasDel && hasAdd) {
				rows.push({
					kind: "replace",
					left: a[dels[x]],
					leftNo: dels[x] + 1,
					right: b[adds[x]],
					rightNo: adds[x] + 1,
				});
			} else if (hasDel) {
				rows.push({ kind: "del", left: a[dels[x]], leftNo: dels[x] + 1 });
			} else {
				rows.push({ kind: "add", right: b[adds[x]], rightNo: adds[x] + 1 });
			}
		}
	}
	return rows;
}

function Gutter({ no }: { no?: number }) {
	return (
		<span className="w-10 shrink-0 select-none border-r border-[var(--hairline)] px-2 text-right text-[11px] tabular-nums text-[var(--ink-subtle)]">
			{no ?? ""}
		</span>
	);
}

function DiffLineText({ text, baseUrl }: { text: string; baseUrl?: string }) {
	const segs = useMemo(() => splitLineSegments(text || ""), [text]);
	if (segs.length === 0) return null;
	return (
		<>
			{segs.map((s, i) =>
				s.type === "image" ? (
					(() => {
						const url = resolveMarkdownAssetUrl(s.src, baseUrl);
						return url ? (
							// eslint-disable-next-line @next/next/no-img-element
							<img
								key={i}
								src={url}
								alt={s.alt}
								title={s.alt}
								width={256}
								height={32}
								loading="lazy"
								referrerPolicy="no-referrer"
								className="mx-0.5 inline-block max-h-8 w-auto max-w-[16rem] rounded border border-[var(--hairline)] align-middle"
							/>
						) : (
							<span key={i} className="italic opacity-70">
								[{s.alt || "image"}]
							</span>
						);
					})()
				) : (
					<span key={i}>{s.value}</span>
				),
			)}
		</>
	);
}

function SplitCell({
	text,
	no,
	variant,
	baseUrl,
}: {
	text?: string;
	no?: number;
	variant: "equal" | "del" | "add" | "empty";
	baseUrl?: string;
}) {
	const bg =
		variant === "del"
			? "bg-[var(--danger)]/10 text-[var(--danger)]"
			: variant === "add"
				? "bg-[var(--semantic-success)]/10 text-[var(--semantic-success)]"
				: variant === "equal"
					? "text-[var(--ink-muted)]"
					: "bg-[var(--surface-1)]";

	return (
		<div className={cn("flex min-h-[1.375rem] min-w-0 overflow-hidden font-mono text-xs", bg)}>
			<Gutter no={no} />
			<span
				className={cn(
					"min-w-0 flex-1 overflow-hidden px-2 py-0.5 whitespace-pre-wrap break-words [overflow-wrap:anywhere] [word-break:break-word]",
					variant === "del"
						? "bg-[var(--danger)]/10"
						: variant === "add"
							? "bg-[var(--semantic-success)]/10"
							: "",
				)}
			>
				{text != null ? <DiffLineText text={text} baseUrl={baseUrl} /> : null}
			</span>
		</div>
	);
}

/** Screen-reader-friendly linear rendering of the diff rows. */
function SrOnlyDiffSummary({ rows }: { rows: Row[] }) {
	const lines: string[] = [];
	for (const r of rows) {
		if (r.kind === "del") lines.push(`Removed: ${r.left ?? ""}`);
		else if (r.kind === "add") lines.push(`Added: ${r.right ?? ""}`);
		else if (r.kind === "replace") {
			lines.push(`Removed: ${r.left ?? ""}`);
			lines.push(`Added: ${r.right ?? ""}`);
		}
	}
	return <pre className="sr-only">{lines.join("\n")}</pre>;
}

export function GithubDiff({
	before,
	after,
	unifiedDiff,
	baseUrl,
	stripBullets = false,
}: {
	before: string | null;
	after: string | null;
	unifiedDiff?: string | null;
	baseUrl?: string;
	stripBullets?: boolean;
}) {
	const [view, setView] = useState<"split" | "unified">("split");
	const [scope, setScope] = useState<"changes" | "full">("changes");
	const contentKey = `${before || ""}\0${after || ""}`;
	const [expandedState, setExpandedState] = useState<{ key: string; set: Set<number> }>({
		key: contentKey,
		set: new Set(),
	});
	const expandedSections = useMemo(
		() => (expandedState.key === contentKey ? expandedState.set : new Set<number>()),
		[expandedState, contentKey],
	);

	// Item-diff modes store each fact as "- key: value". The gutter already
	// carries the +/- marker, so strip the stored bullet before recomputing rows.
	const beforeText = stripBullets ? stripListBullets(before || "") : before || "";
	const afterText = stripBullets ? stripListBullets(after || "") : after || "";
	const tooLarge =
		beforeText.split("\n").length > MAX_LINES ||
		afterText.split("\n").length > MAX_LINES;

	const rows = useMemo(
		() => (tooLarge ? [] : buildRows(beforeText, afterText)),
		[beforeText, afterText, tooLarge],
	);

	const hasContent = Boolean(before || after);

	const added = useMemo(
		() => rows.filter((r) => r.kind === "add" || r.kind === "replace").length,
		[rows],
	);
	const removed = useMemo(
		() => rows.filter((r) => r.kind === "del" || r.kind === "replace").length,
		[rows],
	);

	// Build hunk items (collapsing unchanged stretches in 'changes' mode)
	const diffItems: DiffItem[] = useMemo(() => {
		if (scope === "full" || rows.length === 0) {
			return rows.map((row, index) => ({ type: "row", row, index }));
		}

		// Mark rows that should be visible (changes + context window)
		const visible = new Array<boolean>(rows.length).fill(false);
		let hasAnyChange = false;

		for (let i = 0; i < rows.length; i++) {
			if (rows[i].kind !== "equal") {
				hasAnyChange = true;
				const start = Math.max(0, i - CONTEXT_LINES);
				const end = Math.min(rows.length - 1, i + CONTEXT_LINES);
				for (let j = start; j <= end; j++) {
					visible[j] = true;
				}
			}
		}

		// If no changes detected, show all rows
		if (!hasAnyChange) {
			return rows.map((row, index) => ({ type: "row", row, index }));
		}

		const items: DiffItem[] = [];
		let i = 0;
		while (i < rows.length) {
			if (visible[i] || expandedSections.has(i)) {
				items.push({ type: "row", row: rows[i], index: i });
				i++;
			} else {
				const startIdx = i;
				while (i < rows.length && !visible[i] && !expandedSections.has(i)) {
					i++;
				}
				const endIdx = i - 1;
				const count = endIdx - startIdx + 1;
				// If only 1-2 unchanged lines, show them directly rather than a collapse bar
				if (count <= 2) {
					for (let k = startIdx; k <= endIdx; k++) {
						items.push({ type: "row", row: rows[k], index: k });
					}
				} else {
					items.push({ type: "collapsed", count, startIdx, endIdx });
				}
			}
		}
		return items;
	}, [rows, scope, expandedSections]);

	if (!hasContent) {
		return (
			<p className="text-sm text-[var(--ink-subtle)]">No text content.</p>
		);
	}

	function expandHunk(startIdx: number, endIdx: number) {
		setExpandedState((prev) => {
			const base = prev.key === contentKey ? prev.set : new Set<number>();
			const next = new Set(base);
			for (let k = startIdx; k <= endIdx; k++) {
				next.add(k);
			}
			return { key: contentKey, set: next };
		});
	}

	const host = (() => {
		try {
			if (!baseUrl) return null;
			const parsed = new URL(baseUrl);
			return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.host : null;
		} catch {
			return null;
		}
	})();

	const header = (
		<div className="mb-3 flex flex-wrap items-center justify-between gap-3">
			<div className="flex flex-wrap items-center gap-2 text-sm">
				{host ? (
					<a
						href={baseUrl}
						target="_blank"
						rel="noreferrer"
						className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)] px-2.5 py-1.5 text-xs text-[var(--ink-muted)] transition hover:text-[var(--ink)] hover:border-[var(--hairline-strong)] hover:bg-[var(--surface-2)]"
					>
						<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden className="size-3.5 shrink-0 text-[var(--ink-subtle)]">
							<path d="M6.5 9.5a2.5 2.5 0 0 0 3.54 0l2-2a2.5 2.5 0 0 0-3.54-3.54l-.5.5" />
							<path d="M9.5 6.5a2.5 2.5 0 0 0-3.54 0l-2 2a2.5 2.5 0 0 0 3.54 3.54l.5-.5" />
						</svg>
						<span className="truncate font-mono">{host}</span>
					</a>
				) : (
					<span className="text-[var(--ink-muted)] font-medium text-xs">Before → After</span>
				)}
			</div>

			<div className="flex flex-wrap items-center gap-2">
				<SegmentedControl<"changes" | "full">
					ariaLabel="Diff scope"
					value={scope}
					onChange={setScope}
					options={[
						{ value: "changes", label: "Changes only" },
						{ value: "full", label: "Full page" },
					]}
				/>

				<SegmentedControl<"split" | "unified">
					ariaLabel="Diff view"
					value={view}
					onChange={setView}
					options={[
						{ value: "split", label: "Split" },
						{ value: "unified", label: "Unified" },
					]}
				/>
			</div>
		</div>
	);

	const diffSummaryHeader = (
		<div className="flex items-center justify-between gap-3 border-b border-[var(--hairline)] bg-[var(--surface-1)] px-3 py-2">
			<p className="text-xs font-semibold text-[var(--ink)]">
				{scope === "changes" ? "Changes detected" : "Full document diff"}
			</p>
			{!tooLarge ? (
				<div className="flex items-center gap-1.5 tabular-nums">
					<span className="inline-flex items-center gap-0.5 rounded-full border border-[var(--semantic-success)]/20 bg-[var(--semantic-success)]/10 px-2 py-0.5 text-[0.6875rem] font-semibold text-[var(--semantic-success)]">
						<span aria-hidden>＋</span>{added} added
					</span>
					<span className="inline-flex items-center gap-0.5 rounded-full border border-[var(--danger)]/20 bg-[var(--danger)]/10 px-2 py-0.5 text-[0.6875rem] font-semibold text-[var(--danger)]">
						<span aria-hidden>－</span>{removed} removed
					</span>
				</div>
			) : null}
		</div>
	);

	if (tooLarge) {
		return (
			<div className="min-w-0 w-full max-w-full overflow-hidden">
				{header}
				<CardShell>
					<pre className="diff m-0 w-full min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words p-3 font-mono text-[13px] leading-5 [overflow-wrap:anywhere]">
						{unifiedDiff ? (
							unifiedDiff.split("\n").map((line, i) => {
								const t = line.trimStart();
								if (t.startsWith("+") && !t.startsWith("+++"))
									return (
										<span key={i} className="add block text-[var(--semantic-success)] bg-[var(--semantic-success)]/10">
											{line}
										</span>
									);
								if (t.startsWith("-") && !t.startsWith("---"))
									return (
										<span key={i} className="del block text-[var(--danger)] bg-[var(--danger)]/10">
											{line}
										</span>
									);
								return (
									<span key={i} className="block text-[var(--ink-muted)]">
										{line}
									</span>
								);
							})
						) : (
							<span className="text-[var(--ink-subtle)]">No diff available.</span>
						)}
					</pre>
				</CardShell>
			</div>
		);
	}

	if (view === "unified") {
		return (
			<div className="min-w-0 w-full max-w-full overflow-hidden">
				{header}
				<div className="overflow-hidden rounded-lg border border-[var(--hairline)]">
					{diffSummaryHeader}
					<div className="max-h-[min(75vh,36rem)] overflow-auto bg-[var(--surface-1)]">
						<table className="w-full border-collapse font-mono text-xs">
							<tbody>
								{diffItems.map((item, i) => {
									if (item.type === "collapsed") {
										return (
											<tr key={`collapsed-${i}`} className="bg-[var(--surface-2)] border-y border-[var(--hairline)]">
												<td colSpan={2} className="py-1.5 px-3 text-center text-xs text-[var(--ink-subtle)]">
													<button
														type="button"
														onClick={() => expandHunk(item.startIdx, item.endIdx)}
														className="rounded px-1.5 py-0.5 text-[var(--primary)] hover:opacity-80 font-medium tabular-nums hover:underline inline-flex items-center gap-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
													>
														<span>↕ Expand {item.count} unchanged lines</span>
													</button>
												</td>
											</tr>
										);
									}

									const r = item.row;
									if (r.kind === "equal") {
										return (
											<tr key={`row-${item.index}`} className="hover:bg-[var(--surface-2)] transition">
												<td aria-hidden className="w-8 border-r border-[var(--hairline)] px-2 text-center text-[11px] select-none text-[var(--ink-subtle)]">{r.rightNo ?? r.leftNo}</td>
												<td className="px-3 py-1 whitespace-pre-wrap text-[var(--ink-muted)] break-words">
													<DiffLineText text={r.right ?? r.left ?? ""} baseUrl={baseUrl} />
												</td>
											</tr>
										);
									}

									if (r.kind === "del") {
										return (
											<tr key={`del-${item.index}`} className="bg-[var(--danger)]/10">
												<td aria-hidden className="w-8 border-r border-[var(--hairline)] bg-[var(--danger)]/15 px-2 text-center font-semibold select-none text-[var(--danger)]">−</td>
												<td className="px-3 py-1 break-all whitespace-pre-wrap text-[var(--danger)]">
													<mark className="rounded-sm bg-[var(--danger)]/20 px-0.5 text-[var(--ink)] [box-decoration-break:clone]">
														<DiffLineText text={r.left ?? ""} baseUrl={baseUrl} />
													</mark>
												</td>
											</tr>
										);
									}

									if (r.kind === "add") {
										return (
											<tr key={`add-${item.index}`} className="bg-[var(--semantic-success)]/10">
												<td aria-hidden className="w-8 border-r border-[var(--hairline)] bg-[var(--semantic-success)]/15 px-2 text-center font-semibold select-none text-[var(--semantic-success)]">+</td>
												<td className="px-3 py-1 break-all whitespace-pre-wrap text-[var(--semantic-success)]">
													<mark className="rounded-sm bg-[var(--semantic-success)]/20 px-0.5 text-[var(--ink)] [box-decoration-break:clone]">
														<DiffLineText text={r.right ?? ""} baseUrl={baseUrl} />
													</mark>
												</td>
											</tr>
										);
									}

									return (
										<React.Fragment key={`rep-${item.index}`}>
											<tr className="bg-[var(--danger)]/10">
												<td aria-hidden className="w-8 border-r border-[var(--hairline)] bg-[var(--danger)]/15 px-2 text-center font-semibold select-none text-[var(--danger)]">−</td>
												<td className="px-3 py-1 break-all whitespace-pre-wrap text-[var(--danger)]">
													<mark className="rounded-sm bg-[var(--danger)]/20 px-0.5 text-[var(--ink)] [box-decoration-break:clone]">
														<DiffLineText text={r.left ?? ""} baseUrl={baseUrl} />
													</mark>
												</td>
											</tr>
											<tr className="bg-[var(--semantic-success)]/10">
												<td aria-hidden className="w-8 border-r border-[var(--hairline)] bg-[var(--semantic-success)]/15 px-2 text-center font-semibold select-none text-[var(--semantic-success)]">+</td>
												<td className="px-3 py-1 break-all whitespace-pre-wrap text-[var(--semantic-success)]">
													<mark className="rounded-sm bg-[var(--semantic-success)]/20 px-0.5 text-[var(--ink)] [box-decoration-break:clone]">
														<DiffLineText text={r.right ?? ""} baseUrl={baseUrl} />
													</mark>
												</td>
											</tr>
										</React.Fragment>
									);
								})}
							</tbody>
						</table>
					</div>
				</div>
			</div>
		);
	}

	return (
		<div className="min-w-0 w-full max-w-full overflow-hidden">
			{header}
			{/* Screen-reader alternative: linear added/removed summary of the split view. */}
			<SrOnlyDiffSummary rows={rows} />
			<div className="min-w-0 w-full max-w-full overflow-hidden">
				<CardShell>
					{diffSummaryHeader}
					<div className="grid w-full min-w-0 grid-cols-2 border-b border-[var(--hairline)] bg-[var(--surface-1)] text-[11px] font-semibold uppercase tracking-[0.12em] text-[var(--ink-subtle)]">
						<div className="min-w-0 overflow-hidden px-3 py-1.5">Before</div>
						<div className="min-w-0 overflow-hidden px-3 py-1.5">After</div>
					</div>
					<div className="max-h-[min(75vh,38rem)] w-full min-w-0 max-w-full overflow-auto">
						{diffItems.map((item, i) => {
							if (item.type === "collapsed") {
								return (
									<div
										key={`collapsed-${i}`}
										className="border-y border-[var(--hairline)] bg-[var(--surface-2)] py-1.5 text-center"
									>
										<button
											type="button"
											onClick={() => expandHunk(item.startIdx, item.endIdx)}
											className="inline-flex items-center gap-1.5 rounded px-1.5 py-0.5 text-xs font-medium tabular-nums text-[var(--primary)] hover:opacity-80 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
										>
											<span>↕ Expand {item.count} unchanged lines</span>
										</button>
									</div>
								);
							}

							const r = item.row;
							return (
								<div
									key={`row-${item.index}`}
									style={{ contentVisibility: "auto", containIntrinsicSize: "0 24px" }}
									className="grid w-full min-w-0 grid-cols-2"
								>
									{r.kind === "del" ? (
										<>
											<SplitCell text={r.left} no={r.leftNo} variant="del" baseUrl={baseUrl} />
											<SplitCell variant="empty" baseUrl={baseUrl} />
										</>
									) : r.kind === "add" ? (
										<>
											<SplitCell variant="empty" baseUrl={baseUrl} />
											<SplitCell text={r.right} no={r.rightNo} variant="add" baseUrl={baseUrl} />
										</>
									) : r.kind === "replace" ? (
										<>
											<SplitCell text={r.left} no={r.leftNo} variant="del" baseUrl={baseUrl} />
											<SplitCell text={r.right} no={r.rightNo} variant="add" baseUrl={baseUrl} />
										</>
									) : (
										<>
											<SplitCell text={r.left} no={r.leftNo} variant="equal" baseUrl={baseUrl} />
											<SplitCell text={r.right} no={r.rightNo} variant="equal" baseUrl={baseUrl} />
										</>
									)}
								</div>
							);
						})}
					</div>
				</CardShell>
			</div>
		</div>
	);
}

function CardShell({ children }: { children: React.ReactNode }) {
	return (
		<div className="w-full min-w-0 max-w-full overflow-hidden rounded-lg border border-[var(--hairline)] bg-[var(--surface-1)]">
			{children}
		</div>
	);
}
