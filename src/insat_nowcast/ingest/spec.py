"""Constants from the official INSAT-3D product format specification.

Source
------
"INSAT-3D Data Products Format Document", Version 1.1, February 2014,
Doc. No. SAC/IMDPS/SIPA/DPSG/MSDPD/TN-01/FEB 2014, Data Products Software Group,
Signal and Image Processing Area, Space Applications Centre (SAC), ISRO.
Available at https://www.mosdac.gov.in/docs/INSAT3D_Products.pdf
Security classification in the document itself: "Unrestricted / Open Circulation".

Everything in this file that is marked SPEC comes from that document. Anything marked
OBSERVED is a convention seen in distributed files but *not* stated in the 2014 document
(which predates INSAT-3DR and INSAT-3DS). Keep that distinction - if a judge asks where a
value came from, we must be able to answer precisely.
"""

from __future__ import annotations

from typing import Final

# --------------------------------------------------------------------------------------
# Satellites
# --------------------------------------------------------------------------------------
# SPEC section 1.5 gives only "SS = Satellite ID (e.g. 3D for INSAT-3D)".
# The 3R / 3S identifiers are OBSERVED in distributed INSAT-3DR / INSAT-3DS filenames.
# They are listed here so the parser accepts them, but they are flagged so that
# `Config.strict_satellite_ids` can restrict ingestion to the spec-confirmed set.
SATELLITE_IDS: Final[dict[str, str]] = {
    "3D": "INSAT-3D",
    "3R": "INSAT-3DR",
    "3S": "INSAT-3DS",
}
SPEC_CONFIRMED_SATELLITE_IDS: Final[frozenset[str]] = frozenset({"3D"})

# --------------------------------------------------------------------------------------
# Sensors  (SPEC section 1.5)
# --------------------------------------------------------------------------------------
SENSOR_IDS: Final[dict[str, str]] = {
    "IMG": "IMAGER",
    "SND": "SOUNDER",
}

# --------------------------------------------------------------------------------------
# Processing levels  (SPEC table 1.3 and root attribute 18)
# --------------------------------------------------------------------------------------
PROCESSING_LEVELS: Final[dict[str, str]] = {
    "L1B": "Radiometrically corrected",
    "L1C": "Radiometric + geometric correction (geo-referenced)",
    "L2B": "Geophysical parameters derived from L1B",
    "L2C": "Map-projected geophysical parameters",
    "L2G": "Geophysical parameters gridded at a predefined resolution",
    "L2P": "Geophysical parameters as point datasets",
    "L3B": "Binned geophysical parameters derived from L2B",
    "L3G": "Binned geophysical parameters derived from L2G",
}

# --------------------------------------------------------------------------------------
# Sector mnemonics  (SPEC table 1.4)
# --------------------------------------------------------------------------------------
SECTOR_MNEMONICS: Final[dict[str, str]] = {
    "ASI_MER": "Asia Mercator sector (Imager)",
    "SGP": "Area of interest sector",
    "SA1": "Sounder sector A1",
    "SB1": "Sounder sector B1",
}

# --------------------------------------------------------------------------------------
# Geophysical parameter mnemonics  (SPEC table 1.5, 2.9, 2.11, 2.12)
# --------------------------------------------------------------------------------------
PARAMETER_MNEMONICS: Final[dict[str, str]] = {
    # Per-pixel Imager products, L2B
    "OLR": "Outgoing Longwave Radiation",
    "HEM": "Hydro Estimator derived precipitation",
    "CMK": "Cloud Mask",
    "SST": "Sea Surface Temperature",
    "UTH": "Upper Troposphere Humidity",
    # Gridded Imager products, L2G
    "IMR": "Quantitative Precipitation Estimate (IMSRA method)",
    "GPI": "Quantitative Precipitation Estimate (GPI method)",
    "AOD": "Aerosol Optical Depth",
    # Point Imager products, L2P
    "SMK": "Smoke",
    "FIR": "Fire",
    # Map-projected Imager products, L2C
    "FOG": "Fog",
    "SNW": "Snow Cover",
}

# "STD" is the standard (full-frame) product marker, SPEC section 1.5.
STANDARD_PRODUCT_MARKER: Final[str] = "STD"

#: Everything legal in the trailing XXX field of a product filename.
VALID_QUALIFIERS: Final[frozenset[str]] = frozenset(
    {STANDARD_PRODUCT_MARKER, *PARAMETER_MNEMONICS, *SECTOR_MNEMONICS}
)

# --------------------------------------------------------------------------------------
# Rain-relevant products for this project
# --------------------------------------------------------------------------------------
#: The two operational INSAT rainfall products. M1 ingests these so that M5/M12 can use
#: them as a benchmark. They are NOT model inputs - see the research brief, section 5.3.
RAINFALL_PRODUCTS: Final[frozenset[str]] = frozenset({"HEM", "IMR", "GPI"})

# --------------------------------------------------------------------------------------
# Channel datasets  (SPEC tables 2.6 and 2.7)
# --------------------------------------------------------------------------------------
IMAGER_CHANNEL_DATASETS: Final[tuple[str, ...]] = (
    "IMG_VIS",
    "IMG_SWIR",
    "IMG_MIR",
    "IMG_WV",
    "IMG_TIR1",
    "IMG_TIR2",
)

SOUNDER_CHANNEL_DATASETS: Final[tuple[str, ...]] = (
    *(f"SND_LWIR{i}" for i in range(1, 8)),
    *(f"SND_MWIR{i}" for i in range(1, 6)),
    *(f"SND_SWIR{i}" for i in range(1, 7)),
    "SND_VIS",
)

#: Imager channels this project actually needs (all six - see plan section 03, M4).
REQUIRED_IMAGER_CHANNELS: Final[tuple[str, ...]] = IMAGER_CHANNEL_DATASETS

#: Sounder L2B derived datasets we care about (SPEC table 2.10).
#: These feed the instability features in M4.
SOUNDER_DERIVED_DATASETS: Final[tuple[str, ...]] = (
    "LI",              # Lifted Index
    "WI",              # Wind Index
    "totH2O",          # Total water vapour
    "L1_PREC_WATER",   # Layer-1 precipitable water, 1000-900 mb
    "L2_PREC_WATER",   # Layer-2 precipitable water, 900-700 mb
    "L3_PREC_WATER",   # Layer-3 precipitable water, 700-300 mb
    "MEAN_SURF_PRES",
    "GEO_POT_HEIGHT",
)

# --------------------------------------------------------------------------------------
# Root group attributes  (SPEC table 2.3)
# --------------------------------------------------------------------------------------
#: Attributes we require to be present before accepting a file as valid.
#: Deliberately a small, high-confidence subset - a file missing these is broken,
#: whereas optional attributes vary between ground stations (BES vs IMD).
REQUIRED_ROOT_ATTRS: Final[tuple[str, ...]] = (
    "Acquisition_Date",
    "Acquisition_Time_in_GMT",
    "Processing_Level",
    "Sensor_Id",
    "Satellite_Name",
)

#: Month tokens used in the DDMMMYYYY field. Uppercase, English, three letters.
MONTH_TOKENS: Final[tuple[str, ...]] = (
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
    "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
)

#: Nominal sub-satellite longitude, SPEC root attribute 20.
NOMINAL_SATELLITE_LONGITUDE_DEG: Final[float] = 82.0

#: File extension for all HDF5 products (SPEC table 1.3).
PRODUCT_EXTENSION: Final[str] = ".h5"
