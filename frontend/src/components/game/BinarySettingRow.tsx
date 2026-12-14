import type { ChangeEventHandler, ReactNode } from "react";

import { cn } from "@/lib/utils";

interface BinarySettingRowProps {
  label: string;
  description: string;
  checked: boolean;
  onChange: ChangeEventHandler<HTMLInputElement>;
  icon?: ReactNode;
  className?: string;
}

export function BinarySettingRow({
  label,
  description,
  checked,
  onChange,
  icon,
  className,
}: BinarySettingRowProps) {
  return (
    <label
      data-state={checked ? "on" : "off"}
      className={cn(
        "flex min-h-[4.5rem] cursor-pointer items-center justify-between gap-4 px-0 py-2 text-sm",
        "transition-colors hover:bg-[var(--surface-subtle)]",
        "has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-[var(--ring)]",
        className,
      )}
    >
      <input
        type="checkbox"
        aria-label={label}
        checked={checked}
        onChange={onChange}
        className="sr-only"
      />

      <span className="flex min-w-0 items-center gap-3">
        {icon}
        <span className="min-w-0">
          <span className="block font-medium text-[var(--text-primary)]">
            {label}
          </span>
          <span className="mt-0.5 block text-xs leading-5 text-[var(--text-secondary)]">
            {checked ? "已开启" : "已关闭"} · {description}
          </span>
        </span>
      </span>

      <span
        aria-hidden="true"
        className={cn("relative h-6 w-11 shrink-0 rounded-full transition-colors motion-reduce:transition-none",
          checked ? "bg-[var(--success-foreground)]" : "bg-[var(--border-strong)]")}
      >
        <span className={cn("absolute left-1 top-1 size-4 rounded-full bg-[var(--surface-canvas)] transition-transform motion-reduce:transition-none",
          checked && "translate-x-5")} />
      </span>
    </label>
  );
}
