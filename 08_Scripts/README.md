# Scripts Directory Architecture

This directory houses the operational, preprocessing, modeling, evaluation, and manuscript pipeline for the Riyadh Sandstorm Forecasting project:

```
08_Scripts/
├── riyadh_common.py                 # Core shared config (bounding boxes, thresholds, paths, CDS client)
├── build_final_project_copy.py      # Project packaging & clean copy builder
├── 01_data_acquisition/             # Automated downloaders for CAMS, ERA5 (Surface & Pressure Levels), MODIS
├── 02_data_verification_qaqc/       # QA/QC inspection, range validation & completeness reports
├── 03_collocation_and_features/     # 4-modality alignment, anti-leakage lags & feature store generation
├── 04_model_training_and_tuning/    # Meta-Models, Line A (Tabular ML), Line B (Deep Learning & PINN)
├── 05_evaluation_and_plotting/      # Notebook runners, model export, 300 DPI plotting & E0–E10 pipeline
├── 05_literature_rag/               # Scientific literature retrieval augmented generation (RAG) tools
├── 06_utils/                        # General utilities (usage calculator, telemetry helpers)
├── 07_manuscript_compilation/       # Core manuscript builders, figure generation & Word/Markdown export
│   ├── compile_enhanced_manuscript.py
│   ├── copy_to_original.py
│   ├── export_thesis_to_markdown.py
│   ├── format_ustb_thesis.py
│   ├── generate_manuscript_figures.py
│   ├── integrate_e0_to_e10_into_thesis.py
│   ├── translate_thesis_arabic.py
│   ├── update_full_manuscript.py
│   └── midterm_defense/             # Midterm report, PPTX, assessment form & 100 Q&A PDFs
```
