FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-linux.txt ./
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements-linux.txt && \
    groupadd --gid 10001 app && useradd --uid 10001 --gid app --no-create-home app
COPY app.py portal.py smoke.py candidate.py ozon_mcp.py ozon_details.py ozon_article_summary.py ozon_realization.py ozon_accrual_day.py ozon_return_events.py ozon_posting_status.py finance_gate.py market_cooldown.py wb_mcp.py external_keys.py external_mcp.py oauth_mcp.py gunicorn.conf.py ui.py ./
COPY ozon_unallocated.py ozon_fbo.py ozon_supply_allocation.py ozon_marking.py ./
COPY avito_mcp.py avito_views.py avito_contracts.json ./
COPY market_catalog.py market_actions.py market_https.py market_routes.jsonl ozon_review_reply.py ozon_review_inbox.py price_promo_ozon.py price_promo_wb.py ozon_development.py ozon_supply_prepare.py ozon_card_actions.py ozon_experiments.py ./
COPY ozon_numbered_report_list.py ozon_chat_read.py ozon_questions_read.py ./
COPY market_specs.py market_transport.py expansion_gateway.py ozon_expansion.py ozon_performance.py wb_expansion.py supply_plan.py seller_reports.py ./
COPY seller_views.py seller_ozon_views.py seller_wb_views.py seller_workbooks.py seller_insights.py report_jobs.py ./
COPY ozon_account_quota.py ozon_act_finance.py ozon_act_jobs.py ozon_act_policy.py ozon_act_runtime.py ozon_acts_scheduler.py ./
COPY market_archive.py market_composites.py market_diagnostics.py market_health.py market_history.py posting_discovery.py supply_history.py wb_reports.py wb_legacy_reports.py ./
COPY calculator_ui.py cost_catalog.py cost_integration.py cost_sync.py waf_dashboard.py retry_policy.py ./
COPY content_factory.py content_factory_ui.py content_factory_ai.py content_factory_ai_controls.py content_factory_budget_ui.py content_factory_gateway_token.py content_factory_gateway_wiring.py content_factory_gateway_config.py content_factory_control.py content_factory_fence.py content_factory_n8n_write.py ./
COPY content_factory_analytics.py content_factory_analytics_ui.py ./
COPY content_factory_budget_config.py content_factory_n8n_budget.py content_factory_model_config.py content_factory_cutover.py content_factory_cutover_jobs.py content_factory_cutover_ui.py content_factory_workflow_plan.py ./
COPY content_factory_budget_vault.py content_factory_budget_vault_ui.py ./
COPY content_factory_model_catalog.py content_factory_model_catalog_control.py ./
COPY content_factory_catalog_adapter.py content_factory_catalog_atomic.py content_factory_catalog_endpoint.py content_factory_catalog_fetch.py content_factory_catalog_helper.py content_factory_catalog_invocation.py content_factory_catalog_run.py ./
COPY content_factory_live_schedule.py content_factory_schedule_cli.py content_factory_schedule_pipe_cli.py content_factory_schedule_ui.py ./
COPY content_factory_accounts.py content_factory_accounts_ui.py ./
COPY yandex_backup_admin.py yandex_restore_admin.py ./
USER 10001:10001
EXPOSE 8000
CMD ["gunicorn", "--config", "gunicorn.conf.py", "--bind", "0.0.0.0:8000", "portal:create_portal()"]
