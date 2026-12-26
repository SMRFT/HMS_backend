import os, re
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/Users/parthibanmurugan/Desktop/Live Projects/HMS/HMS_backend/.env")
client = MongoClient(os.environ.get("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=15000)
col = client["Diagnostics"]["core_testdetails"]

# (S.No, Test Name, Current B2B, Revised) - rows with blank Revised are omitted
REVISIONS = [
    (3, "COMPLETE BLOOD COUNT", 90, 110),
    (5, "VITAMIN D (25 - HYDROXY CHOLECALCIFEROL)", 400, 420),
    (6, "FREE T3, FREE T4 & TSH / FREE TFT", 120, 140),
    (7, "VITAMIN B12 (CYANOCOBALAMIN)", 200, 220),
    (8, "URINE FOR CULTURE & SENSITIVITY- AEROBIC", 140, 160),
    (9, "THYRO-5 (T3, T4,TSH, FREE T3 & FREE T4)", 175, 190),
    (10, "CREATININE", 50, 60),
    (11, "IMMUNOGLOBULIN E - TOTAL", 200, 215),
    (12, "LIPID PROFILE", 150, 165),
    (13, "CALCIUM", 50, 60),
    (14, "GLUCOSE - FASTING", 25, 30),
    (15, "ELECTROLYTES (NA, K, CL)", 130, 140),
    (16, "UREA", 50, 60),
    (17, "LIVER FUNCTION TEST", 200, 220),
    (18, "GLUCOSE - POSTPRANDIAL (2 HRS)", 25, 30),
    (19, "FERRITIN", 250, 260),
    (20, "POTTASIUM", 60, 70),
    (21, "RHEUMATOID ARTHRITIS/ RA FACTOR - QUANTITATIVE", 150, 160),
    (22, "URINE COMPLETE ANALYSIS", 50, 60),
    (23, "URIC ACID", 50, 60),
    (24, "SODIUM", 60, 70),
    (25, "C REACTIVE PROTEIN (CRP) - QUANTITATIVE", 150, 160),
    (26, "BETA HUMAN CHORIONIC GONADOTROPHIN - BETA HCG", 150, 160),
    (27, "PROTHROMBIN TIME - PT", 100, 120),
    (28, "(PCR) PROTEIN/ CREATININE RATIO - URINE - SPOT SAMPLE", 175, 190),
    (29, "MAGNESIUM", 200, 220),
    (30, "LACTATE DEHYDROGENASE (LDH)", 175, 190),
    (31, "IRON+TIBC+UIBC", 200, 220),
    (32, "TOTAL PROSTATE SPECIFIC ANTIGEN - PSA", 125, 140),
    (33, "GLUCOSE - RANDOM", 25, 30),
    (34, "PHOSPHORUS", 50, 60),
    (35, "IRON", 130, 140),
    (36, "CA 125", 350, 375),
    (37, "HB", 60, 70),
    (38, "DENGUE ANTIGEN (NS1)", 250, 275),
    (39, "AMYLASE", 150, 160),
    (40, "LIPASE", 200, 225),
    (41, "ABSOLUTE EOSINOPHIL COUNT(AEC)", 70, 80),
    (42, "HEPATITIS C VIRUS ANTIBODY - IgG/Total (ANTI HCV)", 200, 225),
    (43, "HIV", 200, 225),
    (44, "FSH, LH & PROLACTIN", 270, 300),
    (45, "PROLACTIN", 150, 165),
    (46, "DENGUE VIRUS ANTIBODY - IgG & IgM", 500, 525),
    (47, "HBsAg - (HEPATITIS B SURFACE ANTIGEN)", 150, 1650),
    (48, "CORTISOL - 8 AM", 275, 300),
    (49, "TESTOSTERONE - TOTAL", 175, 200),
    (50, "HEPATITIS C VIRUS ANTIBODY (ANTI HCV) - RAPID", 150, 165),
    (51, "(ACR) MICROALBUMIN / CREATININE RATIO, URINE - SPOT SAMPLE", 175, 190),
    (52, "WIDAL TEST (SLIDE METHOD)", 50, 60),
    (53, "BLOOD GROUP & RH TYPE", 50, 75),
    (54, "IRON+ TIBC", 220, 245),
    (55, "URINE ROUTINE", 50, 60),
    (56, "ERYTHROCYTE SEDIMENTATION RATE/ ESR", 50, 60),
    (57, "CARCINO EMBRYONIC ANTIGEN - CEA", 350, 375),
    (58, "CREATININE KINASE/ CREATININE PHOSPHOKINASE (CK/CPK)", 250, 275),
    (59, "HEPATITIS B SURFACE ANTIGEN (HBsAg) - SPOT/ RAPID TEST", 150, 160),
    (60, "VDRL/ RPR", 90, 100),
    (61, "ASPARTATE AMINOTRANSFERASE (AST/SGOT)", 70, 80),
    (63, "Triglycerides", 50, 60),
    (64, "FOLIC ACID/ FOLATE - SERUM", 350, 375),
    (65, "ANTI STREPTOLYSIN O (ASO) TITRE - QUANTITATIVE", 150, 165),
    (66, "COMPLETE BLOOD COUNT WITH ESR", 110, 125),
    (67, "ALANINE AMINOTRANSFERASE (ALT/SGPT)", 70, 80),
    (68, "DENGUE VIRUS ANTIBODY - IgM - Clia", 250, 265),
    (69, "CORTISOL - RANDOM", 275, 300),
    (70, "DENGUE VIRUS ANTIBODY - IgG - Clia", 250, 265),
    (71, "SERUM CORTISOL", 275, 300),
    (72, "LIPID PROFILE [Chol, TGL, HDL, LDL, VLDL & Ratios] - CHC", 150, 165),
    (73, "GLUCOSE- POSTPRANDIAL (1.5 Hours)", 25, 30),
    (74, "CALCIUM, URINE - SPOT SAMPLE", 50, 60),
    (75, "GLUCOSE- POSTPRANDIAL (1 Hr)", 25, 30),
]

def norm(s):
    return re.sub(r"\s+", " ", str(s or "").strip().upper())

all_docs = list(col.find({}, {"_id": 1, "test_name": 1, "L2L_Rate_Card": 1}))
by_norm = {}
for d in all_docs:
    k = norm(d.get("test_name"))
    by_norm.setdefault(k, []).append(d)

updated = 0
not_found = []
for sno, name, cur_b2b, rev in REVISIONS:
    matches = by_norm.get(norm(name), [])
    if not matches:
        not_found.append((sno, name, cur_b2b, rev))
        continue
    for m in matches:
        col.update_one({"_id": m["_id"]}, {"$set": {"L2L_Rate_Card": rev}})
        updated += 1

print(f"Total revisions in list: {len(REVISIONS)}")
print(f"Total documents updated: {updated}")
print(f"Not found ({len(not_found)}):")
for nf in not_found:
    print(" ", nf)
