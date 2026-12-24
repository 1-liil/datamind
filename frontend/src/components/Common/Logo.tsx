import { Link } from "@tanstack/react-router"
import { Database } from "lucide-react"

import { cn } from "@/lib/utils"

interface LogoProps {
  variant?: "full" | "icon" | "responsive"
  className?: string
  asLink?: boolean
}

export function Logo({
  variant = "full",
  className,
  asLink = true,
}: LogoProps) {
  const iconBadge = (
    <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-lg bg-primary text-primary-foreground">
      <Database className="size-4" />
    </span>
  )

  const content =
    variant === "icon" ? (
      <span className={cn("inline-flex items-center", className)}>
        {iconBadge}
      </span>
    ) : variant === "responsive" ? (
      <span className={cn("inline-flex items-center gap-2.5", className)}>
        {iconBadge}
        <span className="text-lg font-bold tracking-tight text-foreground group-data-[collapsible=icon]:hidden">
          DataMind
        </span>
      </span>
    ) : (
      <span className={cn("inline-flex items-center gap-2.5", className)}>
        {iconBadge}
        <span className="text-lg font-bold tracking-tight text-foreground">
          DataMind
        </span>
      </span>
    )

  if (!asLink) {
    return content
  }

  return <Link to="/">{content}</Link>
}
