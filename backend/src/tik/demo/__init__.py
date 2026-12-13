"""The demo portfolio: invented broker reports imported through the real pipeline.

See docs/plan/20-demo-portfolio.md. `generate` writes the reports, `build` imports them and puts
the new demo in the old one's place, `delete` removes a demo, `standins` invents the market data
that isn't stored, and `writers` lays out each broker's files.
"""
