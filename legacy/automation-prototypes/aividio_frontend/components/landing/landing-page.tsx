"use client"

import Link from "next/link"
import { Button } from "@/components/ui/button"
import { Logo } from "@/components/logo"
import { 
  Play, 
  ArrowRight,
  Check,
  Wand2,
  Mic2,
  Layers,
  Upload,
  ChevronRight
} from "lucide-react"

export function LandingPage() {
  return (
    <div className="min-h-screen bg-background">
      {/* Navigation */}
      <nav className="fixed top-0 z-50 w-full bg-background/80 backdrop-blur-xl border-b border-foreground/[0.04]">
        <div className="mx-auto flex h-14 max-w-[1200px] items-center justify-between px-6">
          <div className="flex items-center gap-8">
            <Link href="/" className="flex items-center">
              <Logo size="sm" />
            </Link>
            <div className="hidden items-center gap-6 md:flex">
              {["Features", "Pricing", "Docs"].map((item) => (
                <Link 
                  key={item}
                  href={item === "Pricing" ? "/pricing" : `#${item.toLowerCase()}`}
                  className="text-[13px] text-foreground/50 transition-colors hover:text-foreground"
                >
                  {item}
                </Link>
              ))}
            </div>
          </div>
          <div className="flex items-center gap-4">
            <Link href="/login" className="hidden sm:block text-[13px] text-foreground/50 transition-colors hover:text-foreground">
              Log in
            </Link>
            <Link href="/signup">
              <Button className="h-8 rounded-full px-4 text-[13px] font-medium bg-foreground text-background hover:bg-foreground/90">
                Sign up
              </Button>
            </Link>
          </div>
        </div>
      </nav>

      {/* Hero */}
      <section className="pt-32 pb-24 sm:pt-40 sm:pb-32">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="max-w-3xl">
            <div className="mb-6">
              <Link 
                href="/pricing" 
                className="inline-flex items-center gap-2 text-[13px] text-foreground/50 hover:text-foreground transition-colors group"
              >
                <span className="flex h-5 items-center rounded-full bg-emerald-500/10 px-2 text-[11px] font-medium text-emerald-600">New</span>
                Voice cloning now available
                <ChevronRight className="h-3 w-3 group-hover:translate-x-0.5 transition-transform" />
              </Link>
            </div>
            
            <h1 className="text-[clamp(40px,7vw,72px)] font-semibold tracking-[-0.035em] leading-[1.05]">
              YouTube videos,
              <br />
              <span className="text-foreground/20">made by AI.</span>
            </h1>
            
            <p className="mt-6 max-w-md text-[17px] text-foreground/50 leading-relaxed">
              Create faceless videos in minutes. AI writes scripts, generates voiceovers, edits footage, and publishes directly.
            </p>
            
            <div className="mt-8 flex items-center gap-3">
              <Link href="/signup">
                <Button className="h-10 rounded-full px-5 text-[14px] font-medium bg-foreground text-background hover:bg-foreground/90">
                  Get started
                  <ArrowRight className="ml-2 h-3.5 w-3.5" />
                </Button>
              </Link>
              <Button variant="ghost" className="h-10 rounded-full px-5 text-[14px] font-medium text-foreground/60 hover:text-foreground hover:bg-foreground/[0.03]">
                <Play className="mr-2 h-3.5 w-3.5" />
                Demo
              </Button>
            </div>
          </div>
        </div>
      </section>

      {/* Logos */}
      <section className="border-y border-foreground/[0.04] py-10">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="flex flex-wrap items-center justify-center gap-x-12 gap-y-6 opacity-40">
            {["TechCrunch", "Wired", "Forbes", "The Verge", "Product Hunt"].map((name) => (
              <span key={name} className="text-[14px] font-medium text-foreground/80">{name}</span>
            ))}
          </div>
        </div>
      </section>

      {/* Features Grid */}
      <section className="py-24 sm:py-32">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="mb-16">
            <h2 className="text-[28px] sm:text-[36px] font-semibold tracking-[-0.03em]">
              Everything you need
            </h2>
            <p className="mt-3 text-[16px] text-foreground/50 max-w-md">
              From script to published video, all in one place.
            </p>
          </div>
          
          <div className="grid gap-px bg-foreground/[0.06] rounded-2xl overflow-hidden sm:grid-cols-2">
            {[
              {
                icon: Wand2,
                title: "AI Scripts",
                desc: "Enter a topic. Get a viral-optimized script in seconds.",
              },
              {
                icon: Mic2,
                title: "Voice Generation",
                desc: "50+ natural voices. Clone your own in one click.",
              },
              {
                icon: Layers,
                title: "Auto Editing",
                desc: "Smart cuts, B-roll, captions, transitions. Zero effort.",
              },
              {
                icon: Upload,
                title: "Direct Publishing",
                desc: "Schedule and publish directly to your YouTube channels.",
              },
            ].map((feature) => (
              <div key={feature.title} className="bg-background p-8 sm:p-10">
                <feature.icon className="h-5 w-5 text-foreground/30 mb-5" strokeWidth={1.5} />
                <h3 className="text-[17px] font-semibold text-foreground tracking-[-0.01em]">
                  {feature.title}
                </h3>
                <p className="mt-2 text-[14px] text-foreground/50 leading-relaxed">
                  {feature.desc}
                </p>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* Stats */}
      <section className="border-y border-foreground/[0.04] py-16 sm:py-20">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="grid grid-cols-2 gap-8 sm:grid-cols-4">
            {[
              { value: "12K+", label: "Creators" },
              { value: "2.4M", label: "Videos generated" },
              { value: "4.9", label: "Average rating" },
              { value: "< 3min", label: "Generation time" },
            ].map((stat) => (
              <div key={stat.label}>
                <div className="text-[32px] sm:text-[40px] font-semibold tracking-[-0.03em] text-foreground">
                  {stat.value}
                </div>
                <div className="text-[13px] text-foreground/40 mt-1">{stat.label}</div>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* How it works */}
      <section className="py-24 sm:py-32">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="mb-16">
            <h2 className="text-[28px] sm:text-[36px] font-semibold tracking-[-0.03em]">
              How it works
            </h2>
          </div>
          
          <div className="grid gap-12 sm:grid-cols-3 sm:gap-8">
            {[
              { step: "1", title: "Describe", desc: "Enter your topic or paste an existing script." },
              { step: "2", title: "Generate", desc: "AI creates video with voice, visuals, and editing." },
              { step: "3", title: "Publish", desc: "Review, tweak if needed, publish to YouTube." },
            ].map((item) => (
              <div key={item.step}>
                <div className="text-[11px] font-medium text-foreground/30 mb-3">0{item.step}</div>
                <h3 className="text-[18px] font-semibold text-foreground tracking-[-0.01em]">{item.title}</h3>
                <p className="mt-2 text-[14px] text-foreground/50 leading-relaxed">{item.desc}</p>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* Pricing */}
      <section id="pricing" className="border-t border-foreground/[0.04] py-24 sm:py-32">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="mb-16">
            <h2 className="text-[28px] sm:text-[36px] font-semibold tracking-[-0.03em]">
              Pricing
            </h2>
            <p className="mt-3 text-[16px] text-foreground/50">
              Start free. Upgrade when you need more.
            </p>
          </div>
          
          <div className="grid gap-px bg-foreground/[0.06] rounded-2xl overflow-hidden sm:grid-cols-3 max-w-4xl">
            {[
              {
                name: "Free",
                price: "$0",
                features: ["5 videos/month", "720p export", "Standard voices"],
                cta: "Get started",
              },
              {
                name: "Pro",
                price: "$29",
                period: "/mo",
                features: ["50 videos/month", "1080p export", "All voices", "Analytics"],
                cta: "Start free trial",
                highlight: true,
              },
              {
                name: "Enterprise",
                price: "Custom",
                features: ["Unlimited videos", "4K export", "Voice cloning", "API access"],
                cta: "Contact us",
              }
            ].map((plan) => (
              <div 
                key={plan.name}
                className={`p-8 ${plan.highlight ? "bg-foreground text-background" : "bg-background"}`}
              >
                <div className={`text-[13px] font-medium ${plan.highlight ? "text-background/50" : "text-foreground/40"}`}>
                  {plan.name}
                </div>
                <div className="flex items-baseline mt-2 mb-6">
                  <span className={`text-[36px] font-semibold tracking-[-0.03em] ${plan.highlight ? "text-background" : "text-foreground"}`}>
                    {plan.price}
                  </span>
                  {plan.period && (
                    <span className={`text-[14px] ml-1 ${plan.highlight ? "text-background/40" : "text-foreground/30"}`}>
                      {plan.period}
                    </span>
                  )}
                </div>
                
                <ul className="space-y-2.5 mb-8">
                  {plan.features.map((feature) => (
                    <li key={feature} className={`flex items-center gap-2.5 text-[13px] ${plan.highlight ? "text-background/60" : "text-foreground/50"}`}>
                      <Check className={`h-3.5 w-3.5 ${plan.highlight ? "text-background/40" : "text-foreground/25"}`} strokeWidth={2} />
                      {feature}
                    </li>
                  ))}
                </ul>
                
                <Button 
                  className={`w-full h-9 rounded-full text-[13px] font-medium ${
                    plan.highlight 
                      ? "bg-background text-foreground hover:bg-background/90" 
                      : "bg-foreground text-background hover:bg-foreground/90"
                  }`}
                >
                  {plan.cta}
                </Button>
              </div>
            ))}
          </div>
        </div>
      </section>

      {/* CTA */}
      <section className="border-t border-foreground/[0.04] py-24 sm:py-32">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="max-w-lg">
            <h2 className="text-[28px] sm:text-[36px] font-semibold tracking-[-0.03em]">
              Ready to start?
            </h2>
            <p className="mt-3 text-[16px] text-foreground/50">
              Create your first AI video in under 3 minutes. No credit card required.
            </p>
            <div className="mt-6">
              <Link href="/signup">
                <Button className="h-10 rounded-full px-5 text-[14px] font-medium bg-foreground text-background hover:bg-foreground/90">
                  Get started free
                  <ArrowRight className="ml-2 h-3.5 w-3.5" />
                </Button>
              </Link>
            </div>
          </div>
        </div>
      </section>

      {/* Footer */}
      <footer className="border-t border-foreground/[0.04] py-10">
        <div className="mx-auto max-w-[1200px] px-6">
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-6">
            <div className="flex items-center gap-6">
              <Logo size="sm" className="opacity-40" />
              {["Features", "Pricing", "Docs", "Blog"].map((item) => (
                <Link key={item} href="#" className="text-[12px] text-foreground/30 hover:text-foreground/50 transition-colors">
                  {item}
                </Link>
              ))}
            </div>
            <div className="text-[12px] text-foreground/30">
              2026 AIVidio
            </div>
          </div>
        </div>
      </footer>
    </div>
  )
}
