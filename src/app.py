"""Streamlit UI for Pennywise."""
# pyright: reportMissingImports=false
# pyright: reportMissingModuleSource=false
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import (
    CATEGORY_RULES,
    STORE_COLUMNS,
    append_transaction_store,
    build_chart_export_bundle,
    build_dashboard_figures,
    build_monthly_category_summary,
    clear_transaction_store,
    enrich_transactions,
    load_rules_store,
    load_transaction_store,
    parse_csv_statement,
    parse_custom_rules,
    parse_pdf_statement,
    save_rules_store,
)


def default_rules_text() -> str:
    return "\n".join(
        f"{category}: {', '.join(keywords)}" for category, keywords in CATEGORY_RULES.items()
    )


def render_dashboard(chart_figures: dict[str, object]) -> None:
    st.subheader("Spending by Category")
    st.plotly_chart(chart_figures["spending_by_category"], use_container_width=True, theme=None)

    st.subheader("Monthly Spending Trend")
    st.plotly_chart(chart_figures["monthly_spending_trend"], use_container_width=True, theme=None)

    st.subheader("Account Distribution")
    st.plotly_chart(chart_figures["account_distribution"], use_container_width=True, theme=None)

    st.subheader("Monthly Category Mix")
    st.plotly_chart(chart_figures["monthly_category_mix"], use_container_width=True, theme=None)


def init_state() -> None:
    if "raw_transactions" not in st.session_state:
        st.session_state.raw_transactions = load_transaction_store()
    if "rules_text" not in st.session_state:
        st.session_state.rules_text = load_rules_store(default_rules_text())


st.set_page_config(page_title="Pennywise", layout="wide")
init_state()

page = st.sidebar.selectbox("Main Menu", ["Home", "Analytics"], index=0)

active_rules = parse_custom_rules(st.session_state.rules_text)
if not active_rules:
    active_rules = CATEGORY_RULES

if page == "Home":
    st.title("Home")
    st.caption("Upload monthly statements and review all transactions collected so far.")

    with st.expander("Categorization rules", expanded=False):
        st.write("Add custom rules using one category per line: `Category: keyword1, keyword2`")
        st.session_state.rules_text = st.text_area(
            "Rules",
            value=st.session_state.rules_text,
            height=240,
        )
        save_rules_store(st.session_state.rules_text)
        active_rules = parse_custom_rules(st.session_state.rules_text)
        if not active_rules:
            st.warning("No valid rules detected. Falling back to built-in defaults.")
            active_rules = CATEGORY_RULES

    uploaded_files = st.file_uploader(
        "Upload one or more bank statements",
        type=["csv", "pdf"],
        accept_multiple_files=True,
    )

    c1, c2 = st.columns(2)
    process_clicked = c1.button("Process Uploads", type="primary", use_container_width=True)
    clear_clicked = c2.button("Clear All Transactions", use_container_width=True)

    if clear_clicked:
        clear_transaction_store()
        st.session_state.raw_transactions = pd.DataFrame(columns=STORE_COLUMNS)
        st.success("Cleared all stored transactions.")

    if process_clicked:
        if not uploaded_files:
            st.info("Select files first, then click Process Uploads.")
        else:
            parsed_frames: list[pd.DataFrame] = []
            issues: list[str] = []
            for file in uploaded_files:
                name = file.name.lower()
                try:
                    if name.endswith(".csv"):
                        result = parse_csv_statement(file)
                    elif name.endswith(".pdf"):
                        result = parse_pdf_statement(file)
                    else:
                        issues.append(f"{file.name}: unsupported file type")
                        continue
                    parsed_frames.append(result.df)
                except Exception as exc:
                    issues.append(f"{file.name}: {exc}")

            if parsed_frames:
                incoming = pd.concat(parsed_frames, ignore_index=True)
                st.session_state.raw_transactions = pd.concat(
                    [st.session_state.raw_transactions, incoming],
                    ignore_index=True,
                )
                append_transaction_store(incoming)
                st.success(f"Processed {len(parsed_frames)} file(s).")

            if issues:
                st.warning("Some files could not be fully parsed:")
                for issue in issues:
                    st.write(f"- {issue}")

    if st.session_state.raw_transactions.empty:
        st.info("No transactions yet. Upload files and click Process Uploads.")
    else:
        all_tx = enrich_transactions(st.session_state.raw_transactions.copy(), rules=active_rules)

        st.subheader("Spending Summary")
        st.metric("Total Spend", f"{all_tx['spend'].sum():,.2f}")

        st.subheader("Transactions So Far")
        st.dataframe(
            all_tx[["date", "account", "description", "category", "amount"]],
            use_container_width=True,
            hide_index=True,
        )

if page == "Analytics":
    st.title("Analytics")
    st.caption("Explore charts and exports based on all transactions collected in this session.")

    if st.session_state.raw_transactions.empty:
        st.info("No transactions available. Upload and process files on Home first.")
        st.stop()

    all_tx = enrich_transactions(st.session_state.raw_transactions.copy(), rules=active_rules)

    uncat_count = int((all_tx["category"] == "Uncategorized").sum())
    if uncat_count > 0:
        st.info(f"{uncat_count} transactions are still uncategorized. Update rules on Home to improve coverage.")

    accounts = ["All"] + sorted(all_tx["account"].dropna().unique().tolist())
    selected_account = st.selectbox("Account filter", accounts)
    if selected_account != "All":
        all_tx = all_tx[all_tx["account"] == selected_account]

    cats = sorted(all_tx["category"].dropna().unique().tolist())
    selected_categories = st.multiselect("Category filter", cats, default=cats)
    if selected_categories:
        all_tx = pd.DataFrame(all_tx.loc[all_tx["category"].isin(selected_categories)].copy())

    if all_tx.empty:
        st.warning("No transactions match the selected filters.")
        st.stop()

    chart_figures = build_dashboard_figures(all_tx)
    render_dashboard(chart_figures)

    st.download_button(
        "Download Normalized Transactions",
        data=all_tx.to_csv(index=False).encode("utf-8"),
        file_name="normalized_transactions.csv",
        mime="text/csv",
    )

    summary = build_monthly_category_summary(all_tx)
    st.download_button(
        "Download Monthly Category Summary",
        data=summary.to_csv(index=False).encode("utf-8"),
        file_name="monthly_category_summary.csv",
        mime="text/csv",
    )

    st.subheader("Chart Export")
    st.caption("Download the dashboard charts as a PNG bundle for sharing or archiving.")
    try:
        chart_bundle = build_chart_export_bundle(chart_figures)
        st.download_button(
            "Download Dashboard Charts (PNG Zip)",
            data=chart_bundle,
            file_name="dashboard_charts.zip",
            mime="application/zip",
        )
    except RuntimeError as exc:
        st.warning(str(exc))
