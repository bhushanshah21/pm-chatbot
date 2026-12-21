"""Fictional ground-truth data for the PM advisor sample PDF set.

Every company, person, address and number here is made up for ingestion testing.
Money is kept as Decimal so every total in the PDFs matches the manifest exactly.
"""
from datetime import date, timedelta
from decimal import Decimal as D, ROUND_HALF_UP

GC = {
    "name": "Summit Peak Builders, Inc.",
    "address": "1200 Alder Way, Suite 400, Portland, OR 97205",
    "phone": "(503) 555-0100",
}

PMS = {
    "PM-104": {"pm_id": "PM-104", "name": "Priya Raman", "email": "priya.raman@summitpeak.example", "phone": "(503) 555-0141"},
    "PM-117": {"pm_id": "PM-117", "name": "Marcus Ellery", "email": "marcus.ellery@summitpeak.example", "phone": "(503) 555-0157"},
    "PM-122": {"pm_id": "PM-122", "name": "Dana Whitfield", "email": "dana.whitfield@summitpeak.example", "phone": "(503) 555-0163"},
}
# Project executive sees every project; useful for testing a "sees all" role.
PROJECT_EXECUTIVE = {"pm_id": "PX-201", "name": "Helena Brooks", "email": "helena.brooks@summitpeak.example"}

VENDORS = {
    "V-1001": {"name": "TerraFirm Excavation & Grading, Inc.", "address": "88 Quarry Road, Kent, WA 98032", "contact": "Luis Ortega", "phone": "(253) 555-0118", "email": "lortega@terrafirm.example", "license": "TERRAFE881KZ"},
    "V-1002": {"name": "Granite Line Concrete Co.", "address": "4410 Basalt Avenue, Salem, OR 97301", "contact": "Joanne Pryce", "phone": "(503) 555-0122", "email": "jpryce@granitelineconcrete.example", "license": "CCB 228410"},
    "V-1003": {"name": "BrightWire Electrical Contractors, LLC", "address": "915 Voltage Street, Tacoma, WA 98409", "contact": "Samir Haddad", "phone": "(253) 555-0136", "email": "shaddad@brightwire.example", "license": "BRIGHWE902MN"},
    "V-1004": {"name": "Evergreen Mechanical Services", "address": "2750 Fir Crest Drive, Eugene, OR 97402", "contact": "Karen Oduya", "phone": "(541) 555-0147", "email": "koduya@evergreenmech.example", "license": "CCB 197733"},
    "V-1005": {"name": "Pinnacle Roofing Systems, Inc.", "address": "61 Summit Loop, Meridian, ID 83642", "contact": "Trevor Lindqvist", "phone": "(208) 555-0152", "email": "tlindqvist@pinnacleroof.example", "license": "RCE-44019"},
    "V-1006": {"name": "Keystone Drywall & Interiors", "address": "3308 Gypsum Lane, Nampa, ID 83651", "contact": "Alma Reyes", "phone": "(208) 555-0161", "email": "areyes@keystoneinteriors.example", "license": "RCE-38211"},
    "V-1007": {"name": "Sentinel Fire Protection, Inc.", "address": "700 Hydrant Court, Boise, ID 83709", "contact": "Gareth Mills", "phone": "(208) 555-0174", "email": "gmills@sentinelfp.example", "license": "RCE-40987"},
    "V-1008": {"name": "Ironclad Steel Erectors, Inc.", "address": "19 Foundry Row, Sparks, NV 89431", "contact": "Nadia Petrov", "phone": "(775) 555-0183", "email": "npetrov@ironcladsteel.example", "license": "NV 0084412"},
    "V-1009": {"name": "Northwind Dock & Door Systems", "address": "5120 Freight Parkway, Reno, NV 89502", "contact": "Colin Ashby", "phone": "(775) 555-0190", "email": "cashby@northwinddock.example", "license": "NV 0091276"},
    "V-1010": {"name": "Cascade Timber Framing, LLC", "address": "1440 Cedar Mill Road, Roseville, CA 95678", "contact": "Hector Vance", "phone": "(916) 555-0115", "email": "hvance@cascadetimber.example", "license": "CSLB 1098834"},
    "V-1011": {"name": "Clearview Glazing Co.", "address": "230 Pane Street, West Sacramento, CA 95691", "contact": "Mei Lin Zhao", "phone": "(916) 555-0128", "email": "mzhao@clearviewglazing.example", "license": "CSLB 1067719"},
    "V-1012": {"name": "AquaFlow Plumbing, Inc.", "address": "975 Riverside Blvd, Sacramento, CA 95818", "contact": "Derek Antwi", "phone": "(916) 555-0139", "email": "dantwi@aquaflowplumbing.example", "license": "CSLB 1041253"},
    "V-1013": {"name": "Delta Process Controls, Inc.", "address": "48 Turbine Way, Springfield, OR 97477", "contact": "Ingrid Solberg", "phone": "(541) 555-0166", "email": "isolberg@deltaprocess.example", "license": "CCB 204568"},
}


def d(s):
    return date.fromisoformat(s)


PROJECTS = [
    {
        "project_number": "PRJ-2401", "name": "Harborview Medical Office Building", "slug": "Harborview-Medical-Office",
        "location": "2215 Pacific Avenue, Tacoma, WA 98402",
        "owner": "Cascade Ridge Health Partners, LLC", "owner_rep": "Elaine Moreau, Director of Facilities",
        "pm_id": "PM-104", "superintendent": "Rob Kessler",
        "budget": D("18500000"), "start_date": d("2025-03-03"), "substantial_completion": d("2026-09-30"),
        "delivery_method": "CM at Risk (GMP)", "building_type": "Medical office, 4 stories, 62,000 SF",
        "description": "New four-story medical office building with ground-floor imaging suite, surgical clinic on level 2 and general practice suites on levels 3-4. Includes 180-stall surface parking lot, site utilities and frontage improvements along Pacific Avenue.",
        "milestones": [("Notice to proceed", "2025-03-03"), ("Foundations complete", "2025-06-27"), ("Structure topped out", "2025-11-14"), ("Building dry-in", "2026-02-20"), ("Substantial completion", "2026-09-30")],
    },
    {
        "project_number": "PRJ-2402", "name": "Willow Creek Elementary School Modernization", "slug": "Willow-Creek-Elementary",
        "location": "1900 Willow Creek Drive, Boise, ID 83706",
        "owner": "Willow Creek Joint School District No. 14", "owner_rep": "Dr. Fiona Castellanos, Assistant Superintendent of Operations",
        "pm_id": "PM-117", "superintendent": "Abby Novak",
        "budget": D("12200000"), "start_date": d("2025-06-16"), "substantial_completion": d("2026-08-14"),
        "delivery_method": "Design-Bid-Build (lump sum)", "building_type": "K-5 school renovation, 48,500 SF, occupied campus",
        "description": "Phased modernization of an occupied 1968 elementary school: full roof replacement, new interior partitions and acoustic ceilings in 22 classrooms, fire sprinkler and alarm upgrade, and ADA restroom upgrades. Work is phased around the school calendar with the main shutdown during summer break.",
        "milestones": [("Notice to proceed", "2025-06-16"), ("Roof replacement complete", "2025-09-26"), ("Phase 1 classrooms turned over", "2026-01-05"), ("Phase 2 classrooms turned over", "2026-06-12"), ("Substantial completion", "2026-08-14")],
    },
    {
        "project_number": "PRJ-2403", "name": "Northgate Logistics Warehouse", "slug": "Northgate-Logistics-Warehouse",
        "location": "7700 Northgate Industrial Way, Reno, NV 89506",
        "owner": "Silverline Distribution Holdings, LLC", "owner_rep": "Grant Okafor, VP Real Estate",
        "pm_id": "PM-104", "superintendent": "Tomas Ibarra",
        "budget": D("24800000"), "start_date": d("2025-09-08"), "substantial_completion": d("2027-01-29"),
        "delivery_method": "Design-Build (GMP)", "building_type": "Tilt-up distribution warehouse, 412,000 SF, 36 ft clear",
        "description": "Ground-up tilt-up concrete distribution warehouse with 40 dock positions, 4 drive-in doors, 8,000 SF two-story office, truck courts and trailer parking for 120 trailers. Site includes mass grading of 28 acres and new water, sewer and storm connections.",
        "milestones": [("Notice to proceed", "2025-09-08"), ("Mass grading complete", "2025-12-19"), ("Tilt panels erected", "2026-05-08"), ("Roof structure complete", "2026-08-21"), ("Substantial completion", "2027-01-29")],
    },
    {
        "project_number": "PRJ-2404", "name": "Riverbend Mixed-Use Residences", "slug": "Riverbend-Mixed-Use",
        "location": "310 Riverbend Plaza, Sacramento, CA 95811",
        "owner": "Riverbend Urban Partners, LP", "owner_rep": "Simone Achterberg, Development Manager",
        "pm_id": "PM-122", "superintendent": "Wes Calloway",
        "budget": D("31400000"), "start_date": d("2025-01-13"), "substantial_completion": d("2026-12-18"),
        "delivery_method": "Negotiated GMP", "building_type": "5-over-1 mixed use, 164 units over retail, 198,000 SF",
        "description": "Five-story wood-frame residential building over a concrete podium with 164 apartments, 9,500 SF of ground-floor retail, a rooftop amenity deck and a 120-stall podium garage.",
        "milestones": [("Notice to proceed", "2025-01-13"), ("Podium deck complete", "2025-06-20"), ("Framing topped out", "2025-12-12"), ("Building envelope complete", "2026-05-29"), ("Substantial completion", "2026-12-18")],
    },
    {
        "project_number": "PRJ-2405", "name": "Cedar Point Water Treatment Plant Upgrade", "slug": "Cedar-Point-WTP-Upgrade",
        "location": "4100 Cedar Point Road, Eugene, OR 97408",
        "owner": "Cedar Point Municipal Utility District", "owner_rep": "Raymond Ostrowski, P.E., District Engineer",
        "pm_id": "PM-117", "superintendent": "Lena Fairbanks",
        "budget": D("9600000"), "start_date": d("2026-02-02"), "substantial_completion": d("2027-06-30"),
        "delivery_method": "Progressive Design-Build", "building_type": "Water treatment upgrade, 12 MGD capacity, plant stays in service",
        "description": "Upgrade of a 12 MGD surface water treatment plant while it stays in service: new filter-gallery process piping and high-service pumps, plant-wide SCADA replacement, and a new pre-engineered metal building with access catwalks for the chemical feed area.",
        "milestones": [("Notice to proceed", "2026-02-02"), ("Chemical building enclosed", "2026-07-31"), ("High-service pumps commissioned", "2026-12-11"), ("SCADA cutover", "2027-04-16"), ("Substantial completion", "2027-06-30")],
    },
]

# SOV weight templates for "A" (article-style) subcontracts.
SOV_TEMPLATES = {
    "sitework": [("Mobilization and bonds", 3), ("Erosion control and SWPPP", 4), ("Clearing and demolition", 8), ("Mass excavation", 22), ("Structural fill and compaction", 18), ("Storm drainage system", 15), ("Sanitary sewer", 10), ("Domestic and fire water lines", 9), ("Fine grading", 6), ("Aggregate base for paving", 5)],
    "concrete": [("Mobilization", 2), ("Spread and continuous footings", 18), ("Grade beams and pile caps", 12), ("Slab on grade", 22), ("Elevated slabs and decks", 20), ("Columns and shear walls", 16), ("Reinforcing steel", 8), ("Finishing, curing and sealing", 2)],
    "tiltup": [("Mobilization", 2), ("Footings and foundations", 14), ("Slab on grade, 7 inch", 26), ("Tilt panel casting beds", 5), ("Tilt panels, form and pour", 28), ("Panel erection and bracing", 12), ("Embeds and reinforcing", 9), ("Joint sealants and patching", 4)],
    "podium": [("Mobilization", 2), ("Mat foundation", 16), ("Garage slab on grade", 12), ("Podium columns and walls", 20), ("Post-tensioned podium deck", 30), ("Reinforcing and PT tendons", 14), ("Stair and elevator cores", 6)],
    "electrical": [("Mobilization and submittals", 2), ("Underground conduit and duct bank", 8), ("Service entrance and switchgear", 18), ("Branch power distribution", 22), ("Lighting fixtures and controls", 20), ("Low-voltage rough-in", 10), ("Fire alarm interface", 5), ("Generator and transfer switch", 10), ("Testing and commissioning", 5)],
    "mechanical": [("Mobilization and submittals", 2), ("Rooftop air handling units", 24), ("Ductwork and air distribution", 20), ("Hydronic piping", 12), ("Domestic water and waste piping", 16), ("Plumbing fixtures", 10), ("Controls and BAS", 10), ("Test, adjust and balance", 4), ("Commissioning and training", 2)],
    "roofing": [("Mobilization and safety", 4), ("Tear-off and disposal", 18), ("Tapered insulation", 22), ("TPO membrane, 80 mil", 34), ("Sheet metal flashing and coping", 14), ("Roof drains and overflow scuppers", 5), ("Warranty and inspections", 3)],
    "drywall": [("Mobilization", 2), ("Metal stud framing", 26), ("Gypsum board, hang", 22), ("Tape and finish, Level 4", 18), ("Acoustic ceilings", 22), ("Acoustic insulation", 7), ("Doors frames install", 3)],
    "fireprotection": [("Design and permit drawings", 6), ("Underground fire line and riser", 10), ("Sprinkler mains and branch lines", 38), ("Sprinkler heads", 14), ("Fire alarm panel and devices", 22), ("Testing, inspection and fire marshal walk", 10)],
    "framing": [("Mobilization", 2), ("Level 2 framing", 20), ("Level 3 framing", 19), ("Level 4 framing", 19), ("Level 5 framing", 18), ("Roof trusses and sheathing", 12), ("Shear walls and hold-downs", 10)],
    "plumbing": [("Mobilization and submittals", 2), ("Underground waste and vent", 12), ("Domestic water risers", 16), ("Unit rough-in", 30), ("Unit fixture trim", 20), ("Water heaters and booster pumps", 10), ("Retail and amenity plumbing", 7), ("Testing and disinfection", 3)],
    "processpiping": [("Mobilization and submittals", 2), ("Temporary bypass and dewatering", 6), ("Demolition of existing piping", 7), ("Ductile iron process piping", 30), ("Valves and actuators", 15), ("High-service pumps, furnish", 22), ("Pump installation and alignment", 10), ("Pipe supports and coatings", 5), ("Testing and startup", 3)],
    "metalbuilding": [("Mobilization", 3), ("Shop drawings and engineering", 5), ("Pre-engineered metal building, furnish", 42), ("Building erection", 22), ("Galvanized catwalks and stairs", 18), ("Grating and handrail", 10)],
}


def steel_long_sov():
    """34-line SOV that spans pages, to test multi-page table extraction."""
    lines = [("Mobilization and bonds", 2), ("Shop drawings and connection design", 3)]
    for area in "ABCDEF":
        lines += [
            (f"Area {area} - columns and base plates", 4),
            (f"Area {area} - girders and beams", 3),
            (f"Area {area} - open-web joists", 4),
            (f"Area {area} - roof deck, 1.5 in. Type B", 3),
            (f"Area {area} - bracing and connections", 1),
        ]
    lines += [("Moment frames at office", 2), ("Canopies and dock overhangs", 2)]
    return lines


# Contracts. layout "A" = article-style subcontract with SOV exhibit; "B" = work order with unit-price schedule.
CONTRACTS = [
    # PRJ-2401
    dict(contract_number="SC-2401-01", project_number="PRJ-2401", vendor_id="V-1001", layout="A", scope="Sitework, excavation and site utilities", template="sitework", value=D("1245000"),
         executed="2025-02-18", start="2025-03-03", completion="2025-07-25", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("1200"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2401-02", project_number="PRJ-2401", vendor_id="V-1002", layout="A", scope="Foundations and structural concrete", template="concrete", value=D("2980000"),
         executed="2025-02-24", start="2025-04-07", completion="2025-11-21", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("2500"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2401-03", project_number="PRJ-2401", vendor_id="V-1003", layout="A", scope="Electrical, lighting and low-voltage systems", template="electrical", value=D("2410000"),
         executed="2025-04-10", start="2025-06-02", completion="2026-08-28", payment_terms="Net 45 days from approved pay application", retainage_pct=D("5"), ld_per_day=D("1500"), notice_days=10, warranty_months=12),
    dict(contract_number="SC-2401-04", project_number="PRJ-2401", vendor_id="V-1004", layout="A", scope="HVAC, plumbing and building automation", template="mechanical", value=D("3265000"),
         executed="2025-04-14", start="2025-06-16", completion="2026-09-04", payment_terms="Net 45 days from approved pay application", retainage_pct=D("5"), ld_per_day=D("1500"), notice_days=10, warranty_months=24),
    # PRJ-2402
    dict(contract_number="SC-2402-01", project_number="PRJ-2402", vendor_id="V-1005", layout="A", scope="Roof replacement, TPO membrane system", template="roofing", value=D("1138000"),
         executed="2025-05-28", start="2025-06-16", completion="2025-09-26", payment_terms="Pay-when-paid, within 7 days of receipt of Owner payment", retainage_pct=D("5"), ld_per_day=D("1000"), notice_days=7, warranty_months=240),
    dict(contract_number="SC-2402-02", project_number="PRJ-2402", vendor_id="V-1006", layout="A", scope="Interior framing, drywall and acoustic ceilings", template="drywall", value=D("1642500"),
         executed="2025-06-02", start="2025-07-07", completion="2026-06-12", payment_terms="Pay-when-paid, within 7 days of receipt of Owner payment", retainage_pct=D("5"), ld_per_day=D("750"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2402-03", project_number="PRJ-2402", vendor_id="V-1007", layout="A", scope="Fire sprinkler and fire alarm systems", template="fireprotection", value=D("784000"),
         executed="2025-06-05", start="2025-07-14", completion="2026-07-17", payment_terms="Pay-when-paid, within 7 days of receipt of Owner payment", retainage_pct=D("5"), ld_per_day=D("500"), notice_days=7, warranty_months=12),
    # PRJ-2403
    dict(contract_number="SC-2403-01", project_number="PRJ-2403", vendor_id="V-1001", layout="A", scope="Mass grading and wet utilities", template="sitework", value=D("2875000"),
         executed="2025-08-20", start="2025-09-08", completion="2026-01-30", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("2000"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2403-02", project_number="PRJ-2403", vendor_id="V-1008", layout="A", scope="Structural steel, joists and metal deck", template="steel_long", value=D("4460000"),
         executed="2025-10-01", start="2026-03-02", completion="2026-08-21", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("3000"), notice_days=10, warranty_months=12),
    dict(contract_number="SC-2403-03", project_number="PRJ-2403", vendor_id="V-1002", layout="A", scope="Tilt-up wall panels and slab on grade", template="tiltup", value=D("5120000"),
         executed="2025-09-29", start="2025-12-01", completion="2026-05-08", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("3500"), notice_days=10, warranty_months=12),
    dict(contract_number="SC-2403-04", project_number="PRJ-2403", vendor_id="V-1003", layout="A", scope="Electrical service, power and warehouse lighting", template="electrical", value=D("2390000"),
         executed="2025-11-17", start="2026-04-06", completion="2027-01-15", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("1500"), notice_days=10, warranty_months=12),
    dict(contract_number="SC-2403-05", project_number="PRJ-2403", vendor_id="V-1009", layout="B", scope="Dock levelers, seals and overhead doors", value=D("836400"),
         items=[("Hydraulic dock levelers, 7 x 8 ft, 45,000 lb", D("40"), "EA", D("9600")), ("Insulated overhead sectional doors, 9 x 10 ft", D("40"), "EA", D("7150")), ("Drive-in doors, 14 x 16 ft", D("4"), "EA", D("12400")), ("Dock seals", D("40"), "EA", D("1850")), ("Dock bumpers and LED dock lights", D("40"), "EA", D("545")), ("Installation supervision", D("1"), "LS", D("21000"))],
         executed="2026-02-09", start="2026-08-03", completion="2026-11-20", payment_terms="Net 30 days; 30% deposit released at material release", retainage_pct=D("5"), ld_per_day=D("800"), notice_days=10, warranty_months=24),
    # PRJ-2404
    dict(contract_number="SC-2404-01", project_number="PRJ-2404", vendor_id="V-1002", layout="A", scope="Podium concrete, post-tensioned deck and cores", template="podium", value=D("4780000"),
         executed="2024-12-16", start="2025-01-13", completion="2025-06-20", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("4000"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2404-02", project_number="PRJ-2404", vendor_id="V-1010", layout="A", scope="Wood framing, levels 2 through 5 and roof", template="framing", value=D("3915000"),
         executed="2025-03-03", start="2025-06-23", completion="2025-12-12", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("3500"), notice_days=7, warranty_months=12),
    dict(contract_number="SC-2404-03", project_number="PRJ-2404", vendor_id="V-1011", layout="B", scope="Storefront, windows and sliding doors", value=D("1962000"),
         items=[("Aluminum storefront system, thermally broken", D("6800"), "SF", D("96")), ("Vinyl residential windows", D("412"), "EA", D("1840")), ("Vinyl sliding patio doors", D("86"), "EA", D("3250")), ("Entrance doors and hardware", D("8"), "EA", D("9800")), ("Sealants and flashing", D("1"), "LS", D("68220")), ("Field installation and hoisting", D("1"), "LS", D("125000"))],
         executed="2025-05-19", start="2025-11-03", completion="2026-05-29", payment_terms="Net 45 days from approved pay application", retainage_pct=D("5"), ld_per_day=D("1200"), notice_days=10, warranty_months=60),
    dict(contract_number="SC-2404-04", project_number="PRJ-2404", vendor_id="V-1012", layout="A", scope="Plumbing systems, residential and retail", template="plumbing", value=D("2284000"),
         executed="2025-02-10", start="2025-03-17", completion="2026-11-20", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("1500"), notice_days=7, warranty_months=12),
    # PRJ-2405
    dict(contract_number="SC-2405-01", project_number="PRJ-2405", vendor_id="V-1013", layout="B", scope="SCADA, PLC panels and instrumentation", value=D("1486000"),
         items=[("PLC control panels, NEMA 4X", D("6"), "EA", D("64500")), ("Instrumentation: flow, level and analyzers", D("1"), "LS", D("412000")), ("SCADA software, servers and HMI", D("1"), "LS", D("286000")), ("Single-mode fiber network", D("4800"), "LF", D("18.75")), ("Programming and integration", D("1240"), "HR", D("165")), ("Startup, cutover support and training", D("1"), "LS", D("106400"))],
         executed="2026-03-16", start="2026-05-04", completion="2027-04-16", payment_terms="Net 30 days from approved invoice", retainage_pct=D("5"), ld_per_day=D("1000"), notice_days=14, warranty_months=24),
    dict(contract_number="SC-2405-02", project_number="PRJ-2405", vendor_id="V-1004", layout="A", scope="Process piping, valves and high-service pumps", template="processpiping", value=D("2734000"),
         executed="2026-03-02", start="2026-04-13", completion="2026-12-11", payment_terms="Net 30 days from approved pay application", retainage_pct=D("5"), ld_per_day=D("2000"), notice_days=14, warranty_months=24),
    dict(contract_number="SC-2405-03", project_number="PRJ-2405", vendor_id="V-1008", layout="A", scope="Pre-engineered metal building and access catwalks", template="metalbuilding", value=D("912000"),
         executed="2026-02-23", start="2026-04-20", completion="2026-07-31", payment_terms="Net 30 days from approved pay application", retainage_pct=D("10"), ld_per_day=D("750"), notice_days=10, warranty_months=12),
]

# Change orders, in issue order per contract.
CHANGE_ORDERS = [
    dict(co_number="CO-2401-001", contract_number="SC-2401-01", issued="2025-04-02", reason_category="Differing site condition",
         title="Removal of unsuitable soils and import of structural fill",
         description="During mass excavation at the building pad, the geotechnical engineer identified soft organic silt 3 to 5 feet below design subgrade across grid lines C-F. Over-excavate unsuitable material, haul off site and replace with imported structural fill compacted to 95% modified Proctor.",
         lines=[("Over-excavation and off-haul of unsuitable soils", D("1850"), "CY", D("38.00")), ("Import and place structural fill", D("1850"), "CY", D("42.50")), ("Additional geotechnical testing and observation", D("1"), "LS", D("6400"))],
         schedule_days=6, status="Approved", status_date="2025-04-18", decided_by="Elaine Moreau (Owner) / Priya Raman (GC)", rejection_reason=None),
    dict(co_number="CO-2401-002", contract_number="SC-2401-03", issued="2025-10-20", reason_category="Owner request",
         title="Added power for MRI imaging suite",
         description="Owner added a 1.5T MRI unit to the ground-floor imaging suite after design. Provide a dedicated 400A panelboard and feeders, isolated-ground receptacle circuits, and coordination with the RF shielding vendor.",
         lines=[("400A panelboard, feeders and terminations", D("1"), "LS", D("48200")), ("Isolated-ground receptacle circuits", D("24"), "EA", D("685")), ("RF shielding coordination", D("32"), "HR", D("145"))],
         schedule_days=10, status="Approved", status_date="2025-11-07", decided_by="Elaine Moreau (Owner) / Priya Raman (GC)", rejection_reason=None),
    dict(co_number="CO-2401-003", contract_number="SC-2401-04", issued="2026-02-12", reason_category="Value engineering",
         title="Substitute VRF system for specified rooftop units (credit)",
         description="Value engineering proposal to delete four specified packaged rooftop units serving levels 3 and 4 and provide a variable refrigerant flow system with dedicated outdoor air unit. Net credit to the subcontract.",
         lines=[("Delete specified packaged rooftop units", D("4"), "EA", D("-61500")), ("Furnish and install VRF system with DOAS", D("1"), "LS", D("198750"))],
         schedule_days=0, status="Pending", status_date=None, decided_by=None, rejection_reason=None),
    dict(co_number="CO-2402-001", contract_number="SC-2402-01", issued="2025-08-08", reason_category="Differing site condition",
         title="Replace deteriorated roof deck found during tear-off",
         description="Tear-off over the gymnasium and Wing B exposed corroded metal deck that does not meet fastening requirements. Remove and replace damaged deck with 1.5 in. 20 ga Type B deck, including extra crane days.",
         lines=[("Remove and replace corroded metal deck", D("6200"), "SF", D("9.75")), ("Additional crane days", D("3"), "DAY", D("2850"))],
         schedule_days=5, status="Approved", status_date="2025-08-22", decided_by="Dr. Fiona Castellanos (Owner) / Marcus Ellery (GC)", rejection_reason=None),
    dict(co_number="CO-2402-002", contract_number="SC-2402-03", issued="2026-01-06", reason_category="Code requirement",
         title="Additional fire alarm devices per fire marshal plan review",
         description="Fire marshal plan review comments require additional horn/strobe coverage in the corridors and library, and duct smoke detectors at six relocated air handlers.",
         lines=[("Horn/strobe notification devices", D("38"), "EA", D("412")), ("Duct smoke detectors", D("6"), "EA", D("1180")), ("Panel reprogramming and re-test", D("1"), "LS", D("3250"))],
         schedule_days=0, status="Approved", status_date="2026-01-15", decided_by="Dr. Fiona Castellanos (Owner) / Marcus Ellery (GC)", rejection_reason=None),
    dict(co_number="CO-2402-003", contract_number="SC-2402-02", issued="2026-04-20", reason_category="Acceleration",
         title="Overtime to recover Phase 2 classroom schedule",
         description="Subcontractor requests premium-time compensation to recover a three-week delay in Phase 2 ceiling installation so classrooms can be turned over on June 12, 2026.",
         lines=[("Premium-time labor", D("640"), "HR", D("58.00")), ("Additional supervision", D("80"), "HR", D("92.00"))],
         schedule_days=0, status="Rejected", status_date="2026-05-04", decided_by="Marcus Ellery (GC)",
         rejection_reason="Delay was caused by late subcontractor material deliveries; acceleration is at subcontractor's own cost under Article 6."),
    dict(co_number="CO-2403-001", contract_number="SC-2403-02", issued="2026-01-08", reason_category="Escalation",
         title="Structural steel material price escalation",
         description="Mill price increase on wide-flange shapes between bid and mill order, payable under the material escalation clause of the subcontract (Article 4.4). Escalation applied to 312 tons at the documented index difference.",
         lines=[("Wide-flange material escalation", D("312"), "TON", D("186.00"))],
         schedule_days=0, status="Approved", status_date="2026-01-20", decided_by="Grant Okafor (Owner) / Priya Raman (GC)", rejection_reason=None),
    dict(co_number="CO-2403-002", contract_number="SC-2403-02", issued="2026-02-23", reason_category="Owner request",
         title="Added mezzanine framing at office area",
         description="Owner revision R3 adds a 5,600 SF storage mezzanine adjacent to the office. Furnish and erect mezzanine framing, composite deck and additional crane days.",
         lines=[("Mezzanine structural steel", D("48"), "TON", D("4150")), ("Composite metal deck", D("5600"), "SF", D("7.20")), ("Additional erection crane days", D("4"), "DAY", D("3100"))],
         schedule_days=12, status="Approved", status_date="2026-03-09", decided_by="Grant Okafor (Owner) / Priya Raman (GC)", rejection_reason=None),
    dict(co_number="CO-2403-003", contract_number="SC-2403-04", issued="2026-06-29", reason_category="Owner request",
         title="Upgrade warehouse lighting to LED high-bay with sensors",
         description="Proposal to replace specified fluorescent high-bay fixtures with LED high-bay fixtures and occupancy-based lighting controls.",
         lines=[("LED high-bay fixtures", D("220"), "EA", D("465")), ("Credit for specified fixtures", D("220"), "EA", D("-310")), ("Networked lighting controls", D("1"), "LS", D("21600"))],
         schedule_days=0, status="Rejected", status_date="2026-07-15", decided_by="Grant Okafor (Owner)",
         rejection_reason="Owner will purchase fixtures directly under its national account; work to proceed as originally specified."),
    dict(co_number="CO-2403-004", contract_number="SC-2403-05", issued="2026-10-02", reason_category="Owner request",
         title="Add six dock positions on the east elevation",
         description="Owner tenant requirement adds six dock positions on the east elevation. Furnish and install levelers, overhead doors and seals matching the base contract.",
         lines=[("Hydraulic dock levelers", D("6"), "EA", D("9875")), ("Insulated overhead sectional doors", D("6"), "EA", D("7420")), ("Dock seals", D("6"), "EA", D("1960"))],
         schedule_days=8, status="Pending", status_date=None, decided_by=None, rejection_reason=None),
    dict(co_number="CO-2404-001", contract_number="SC-2404-02", issued="2025-07-28", reason_category="Design change / RFI",
         title="Revised shear wall nailing and hold-downs per RFI 47",
         description="Structural engineer's response to RFI 47 revises shear wall nailing schedule on levels 2-3 and adds hold-downs at corridor walls.",
         lines=[("Additional hold-down assemblies", D("312"), "EA", D("86")), ("Framing labor for revised nailing", D("420"), "HR", D("74"))],
         schedule_days=4, status="Approved", status_date="2025-08-11", decided_by="Simone Achterberg (Owner) / Dana Whitfield (GC)", rejection_reason=None),
    dict(co_number="CO-2404-002", contract_number="SC-2404-03", issued="2025-10-13", reason_category="Code requirement",
         title="Upgrade residential glazing to dual-pane low-E",
         description="Title 24 energy compliance review requires upgrading residential window and slider glazing to dual-pane low-E with argon fill.",
         lines=[("Dual-pane low-E glazing upgrade", D("8400"), "SF", D("6.85"))],
         schedule_days=3, status="Approved", status_date="2025-10-27", decided_by="Simone Achterberg (Owner) / Dana Whitfield (GC)", rejection_reason=None),
    dict(co_number="CO-2404-003", contract_number="SC-2404-04", issued="2026-03-23", reason_category="Owner request",
         title="Delete rooftop amenity kitchen plumbing (credit)",
         description="Owner deleted the rooftop amenity kitchen. Delete fixtures and rough-in for the kitchen, less restocking charges for fixtures already purchased.",
         lines=[("Delete kitchen fixtures and rough-in", D("1"), "LS", D("-38600")), ("Restocking charge for purchased fixtures", D("1"), "LS", D("2150"))],
         schedule_days=0, status="Approved", status_date="2026-04-06", decided_by="Simone Achterberg (Owner) / Dana Whitfield (GC)", rejection_reason=None),
    dict(co_number="CO-2405-001", contract_number="SC-2405-02", issued="2026-06-08", reason_category="Differing site condition",
         title="Replace corroded existing 16-inch valves",
         description="Exposed existing 16 in. filter effluent butterfly valves are seized and corroded and cannot be reused as shown. Replace two valves, including temporary bypass pumping to keep the plant in service.",
         lines=[("16 in. butterfly valves with actuators", D("2"), "EA", D("14800")), ("Temporary bypass pumping", D("5"), "DAY", D("3450")), ("Pipefitter labor", D("96"), "HR", D("118"))],
         schedule_days=9, status="Approved", status_date="2026-06-22", decided_by="Raymond Ostrowski (Owner) / Marcus Ellery (GC)", rejection_reason=None),
    dict(co_number="CO-2405-002", contract_number="SC-2405-01", issued="2026-11-30", reason_category="Owner request",
         title="Add industrial firewall and secure remote access",
         description="District IT security standard issued after award requires an industrial firewall pair between the SCADA and business networks and a secure remote access gateway.",
         lines=[("Industrial firewall appliances", D("2"), "EA", D("8950")), ("Configuration and penetration testing", D("64"), "HR", D("165"))],
         schedule_days=0, status="Pending", status_date=None, decided_by=None, rejection_reason=None),
]


def money_round(x):
    return x.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def split_sov(value, template_rows):
    total_w = sum(w for _, w in template_rows)
    rows, running = [], D("0")
    for i, (desc, w) in enumerate(template_rows):
        if i == len(template_rows) - 1:
            amt = value - running
        else:
            amt = (value * D(w) / D(total_w)).quantize(D("100"), rounding=ROUND_HALF_UP)
        running += amt
        rows.append({"item": f"{i + 1:02d}", "description": desc, "quantity": D("1"), "unit": "LS", "unit_price": amt, "amount": amt})
    return rows


def build():
    """Return fully computed projects / contracts / change orders."""
    projects = {p["project_number"]: dict(p) for p in PROJECTS}
    contracts = {}
    for c in CONTRACTS:
        c = dict(c)
        c["vendor"] = dict(VENDORS[c["vendor_id"]], vendor_id=c["vendor_id"])
        if c["layout"] == "A":
            tmpl = steel_long_sov() if c["template"] == "steel_long" else SOV_TEMPLATES[c["template"]]
            c["sov"] = split_sov(c["value"], tmpl)
        else:
            c["sov"] = [{"item": f"{i + 1:02d}", "description": desc, "quantity": q, "unit": u, "unit_price": up, "amount": money_round(q * up)}
                        for i, (desc, q, u, up) in enumerate(c["items"])]
        assert sum(r["amount"] for r in c["sov"]) == c["value"], c["contract_number"]
        for k in ("executed", "start", "completion"):
            c[k] = d(c[k])
        c["change_orders"] = []
        contracts[c["contract_number"]] = c

    cos = []
    for co in CHANGE_ORDERS:
        co = dict(co)
        c = contracts[co["contract_number"]]
        co["project_number"] = c["project_number"]
        co["vendor_name"] = c["vendor"]["name"]
        co["line_items"] = [{"item": i + 1, "description": desc, "quantity": q, "unit": u, "unit_price": up, "amount": money_round(q * up)}
                            for i, (desc, q, u, up) in enumerate(co.pop("lines"))]
        co["amount"] = sum(li["amount"] for li in co["line_items"])
        prior = [p for p in c["change_orders"] if p["status"] == "Approved"]
        co["original_contract_value"] = c["value"]
        co["prior_approved_changes"] = sum((p["amount"] for p in prior), D("0"))
        co["contract_value_prior"] = c["value"] + co["prior_approved_changes"]
        co["revised_contract_value"] = co["contract_value_prior"] + co["amount"]
        prior_days = sum(p["schedule_days"] for p in prior)
        co["original_completion"] = c["completion"]
        co["prior_approved_days"] = prior_days
        co["revised_completion"] = c["completion"] + timedelta(days=prior_days + co["schedule_days"])
        co["issued"] = d(co["issued"])
        co["status_date"] = d(co["status_date"]) if co["status_date"] else None
        c["change_orders"].append(co)
        cos.append(co)

    for c in contracts.values():
        approved = [x for x in c["change_orders"] if x["status"] == "Approved"]
        c["approved_change_total"] = sum((x["amount"] for x in approved), D("0"))
        c["current_contract_value"] = c["value"] + c["approved_change_total"]
        c["pending_change_total"] = sum((x["amount"] for x in c["change_orders"] if x["status"] == "Pending"), D("0"))
        c["current_completion"] = c["completion"] + timedelta(days=sum(x["schedule_days"] for x in approved))

    for p in projects.values():
        p["pm"] = PMS[p["pm_id"]]
        p["project_executive"] = PROJECT_EXECUTIVE
        p["contracts"] = [c for c in contracts.values() if c["project_number"] == p["project_number"]]
        p["change_orders"] = [x for x in cos if x["project_number"] == p["project_number"]]
        for k in ("start_date", "substantial_completion"):
            pass
        p["milestones"] = [(n, d(s)) for n, s in p["milestones"]]
        # Budget by cost code: each subcontracted trade carries 6% over its contract value.
        lines = []
        codes = {"sitework": "31 00 00", "concrete": "03 30 00", "tiltup": "03 47 00", "podium": "03 38 00", "electrical": "26 00 00",
                 "mechanical": "23 00 00", "roofing": "07 50 00", "drywall": "09 20 00", "fireprotection": "21 00 00", "steel_long": "05 12 00",
                 "framing": "06 10 00", "plumbing": "22 00 00", "processpiping": "40 05 00", "metalbuilding": "13 34 19"}
        b_codes = {"SC-2403-05": "11 13 00", "SC-2404-03": "08 40 00", "SC-2405-01": "40 90 00"}
        for c in p["contracts"]:
            code = codes.get(c.get("template")) or b_codes[c["contract_number"]]
            lines.append({"cost_code": code, "description": c["scope"], "budget": (c["value"] * D("1.06")).quantize(D("1000"), rounding=ROUND_HALF_UP), "committed": c["value"]})
        gc_amt = (p["budget"] * D("0.08")).quantize(D("1000"))
        cont_amt = (p["budget"] * D("0.05")).quantize(D("1000"))
        other = p["budget"] - gc_amt - cont_amt - sum(l["budget"] for l in lines)
        assert other > 0
        lines.sort(key=lambda l: l["cost_code"])
        p["budget_lines"] = [{"cost_code": "01 00 00", "description": "General conditions and general requirements", "budget": gc_amt, "committed": D("0")}] + lines + [
            {"cost_code": "-", "description": "Other trades (not yet committed)", "budget": other, "committed": D("0")},
            {"cost_code": "-", "description": "Owner-approved contingency", "budget": cont_amt, "committed": D("0")},
        ]
        assert sum(l["budget"] for l in p["budget_lines"]) == p["budget"]
    return projects, contracts, cos
