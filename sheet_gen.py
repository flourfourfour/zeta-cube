import argparse
import glob
import os
import re
import sys
import time
import pandas as pd
import requests

DEFAULT_LIST = "modovintage_cube"
CUBECOBRA_URL = "https://cubecobra.com/cube/api/cubelist/{}"
# Matches cubecobra.com/cube/overview/<id>, /cube/list/<id>, /c/<id>, etc.
CUBECOBRA_LINK = re.compile(r"cubecobra\.com/(?:cube/[a-z]+|c)/([^/?#\s]+)", re.IGNORECASE)
SCRYFALL_COLLECTION_URL = "https://api.scryfall.com/cards/collection"
HEADERS = {"User-Agent": "CubeExportScript/1.0", "Accept": "*/*"}

# Layouts representing true double-sided cards in Scryfall
DOUBLE_FACED_LAYOUTS = {"transform", "modal_dfc", "reversible_card"}


def format_wubrg_text(text: str) -> str:
    """Converts bracketed symbols like {W}, {U}, {T} into plain text."""
    if not text:
        return ""
    return re.sub(r"\{([^}]+)\}", r"\1", text)


def format_typeline(typeline: str) -> str:
    """Converts 'Creature — Bird' to 'Summon Bird' and strips all dashes."""
    if not typeline:
        return ""

    faces = typeline.split(" // ")
    cleaned_faces = []

    for face in faces:
        if re.search(r"\bCreature\b\s*[—–-]\s*", face):
            face = re.sub(r"\bCreature\b\s*[—–-]\s*", "Summon ", face)
        elif re.search(r"\bCreature\b", face):
            face = re.sub(r"\bCreature\b", "Summon", face)

        # Remove any other dashes
        face = re.sub(r"\s*[—–-]\s*", " ", face)
        face = re.sub(r"\s+", " ", face).strip()
        cleaned_faces.append(face)

    return " // ".join(cleaned_faces)


def fetch_cube_card_names(cube_id: str, log=print) -> list[str]:
    """Fetches list of card names from CubeCobra (one entry per copy in the cube)."""
    log(f"Fetching cube list for '{cube_id}' from CubeCobra...")
    resp = requests.get(CUBECOBRA_URL.format(cube_id), headers=HEADERS)
    resp.raise_for_status()

    card_names = [
        line.strip() for line in resp.text.splitlines() if line.strip()
    ]
    log(f"Found {len(card_names)} cards in the cube.")
    return card_names


# Section headers used by Arena, MTGO, Moxfield, Archidekt etc. exports
SECTION_HEADERS = {
    "deck", "main", "maindeck", "main deck", "mainboard", "sideboard", "side",
    "commander", "commanders", "companion", "maybeboard", "considering", "about", "tokens",
}
SKIPPED_SECTIONS = {"maybeboard", "considering", "about", "tokens"}

# "4 Lightning Bolt", "4x Lightning Bolt", "SB: 2 Duress", "1 Sol Ring (CMM) 400 *F*", or a bare name
DECK_LINE = re.compile(
    r"^(?:SB:\s*)?(?:(\d+)\s*[xX]?\s+)?(.+?)"
    r"(?:\s+\([A-Za-z0-9]{2,6}\)(?:\s+[^\s*]+)?)?(?:\s+\*[A-Za-z]+\*)*$"
)


def parse_card_list(text: str, log=print) -> dict[str, int]:
    """Turns pasted decklists and/or CubeCobra links into {card name: quantity}."""
    quantities: dict[str, int] = {}
    display_names: dict[str, str] = {}
    section = "deck"

    def add(name: str, qty: int):
        key = name.strip().lower()
        if not key:
            return
        display_names.setdefault(key, name.strip())
        quantities[key] = quantities.get(key, 0) + qty

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        cube = CUBECOBRA_LINK.search(line)
        if cube:
            for name in fetch_cube_card_names(cube.group(1), log=log):
                add(name, 1)
            continue

        header = re.sub(r"^(?://|#)\s*", "", line).rstrip(":").strip().lower()
        header = re.sub(r"\s*\(\d+\)$", "", header)  # "Sideboard (15)"
        if header in SECTION_HEADERS:
            section = header
            continue
        if line.startswith(("//", "#")) or section in SKIPPED_SECTIONS:
            continue

        m = DECK_LINE.match(line)
        if m:
            add(m.group(2), int(m.group(1) or 1))

    return {display_names[k]: q for k, q in quantities.items()}


def fetch_scryfall_card_data(card_names: list[str], log=print) -> tuple[list[dict], list[str]]:
    """Queries Scryfall's /cards/collection endpoint in batches of 75.
    Returns (cards found, names not found)."""
    cards_data = []
    not_found = []
    batch_size = 75

    for i in range(0, len(card_names), batch_size):
        # Scryfall won't match "Fire // Ice" by its full name, only by the front face
        batch = [{"name": name.split(" // ")[0]} for name in card_names[i : i + batch_size]]
        log(
            f"Querying Scryfall for cards {i+1} to {min(i + batch_size, len(card_names))}..."
        )

        response = requests.post(
            SCRYFALL_COLLECTION_URL, json={"identifiers": batch}, headers=HEADERS
        )
        if response.status_code == 200:
            payload = response.json()
            cards_data.extend(payload.get("data", []))
            not_found.extend(x.get("name", "") for x in payload.get("not_found", []))
        else:
            log(f"Failed batch: HTTP {response.status_code}")
            not_found.extend(b["name"] for b in batch)

        time.sleep(0.1)

    return cards_data, not_found


def process_cards(cards: list[dict]) -> pd.DataFrame:
    rows = []

    for card in cards:
        layout = card.get("layout", "")
        card_faces = card.get("card_faces")

        # 1. Double-sided cards (Transform cards, MDFCs, etc.) -> Split into 2 separate rows
        if layout in DOUBLE_FACED_LAYOUTS and card_faces and len(card_faces) >= 2:
            for face in card_faces:
                face_name = face.get("name", "")
                face_mana = format_wubrg_text(face.get("mana_cost", ""))
                face_oracle = format_wubrg_text(face.get("oracle_text", ""))
                raw_typeline = face.get("type_line", "")
                formatted_type = format_typeline(raw_typeline)

                pt = ""
                if (
                    ("Creature" in raw_typeline or "Vehicle" in raw_typeline)
                    and "power" in face
                    and "toughness" in face
                ):
                    pt = f"{face['power']}/{face['toughness']}"

                rows.append(
                    {
                        "Name of the card": face_name,
                        "Mana Cost": face_mana,
                        "Oracle Text": face_oracle,
                        "Typeline": formatted_type,
                        "Power / Toughness": pt,
                    }
                )

        # 2. Single-sided cards with multiple faces on one card (e.g. Split cards like Fire // Ice)
        elif card_faces and not card.get("oracle_text"):
            name = card.get("name")
            mana_costs = [
                format_wubrg_text(f.get("mana_cost", "")) for f in card_faces
            ]
            typelines = [
                format_typeline(f.get("type_line", "")) for f in card_faces
            ]
            oracle_texts = [
                format_wubrg_text(f.get("oracle_text", "")) for f in card_faces
            ]

            pt_list = []
            for f in card_faces:
                if "power" in f and "toughness" in f:
                    pt_list.append(f"{f['power']}/{f['toughness']}")
                else:
                    pt_list.append("-")

            rows.append(
                {
                    "Name of the card": name,
                    "Mana Cost": " // ".join(mana_costs).strip(),
                    "Oracle Text": "\n//\n".join(oracle_texts).strip(),
                    "Typeline": " // ".join(typelines).strip(),
                    "Power / Toughness": (
                        " // ".join(pt_list)
                        if any(pt != "-" for pt in pt_list)
                        else ""
                    ),
                }
            )

        # 3. Standard single-faced cards
        else:
            name = card.get("name")
            mana_cost = format_wubrg_text(card.get("mana_cost", ""))
            oracle_text = format_wubrg_text(card.get("oracle_text", ""))
            raw_typeline = card.get("type_line", "")
            typeline = format_typeline(raw_typeline)

            pt = ""
            if (
                ("Creature" in raw_typeline or "Vehicle" in raw_typeline)
                and "power" in card
                and "toughness" in card
            ):
                pt = f"{card['power']}/{card['toughness']}"

            rows.append(
                {
                    "Name of the card": name,
                    "Mana Cost": mana_cost,
                    "Oracle Text": oracle_text,
                    "Typeline": typeline,
                    "Power / Toughness": pt,
                }
            )

    return pd.DataFrame(rows)


def list_paths(list_name: str) -> tuple[str, str]:
    """(raw Scryfall CSV, edited CSV with layouts) for a named card list."""
    return f"{list_name}.csv", f"{list_name}_edited.csv"


def available_lists() -> list[str]:
    names = set()
    for path in glob.glob("*.csv"):
        base = os.path.splitext(os.path.basename(path))[0]
        names.add(base[: -len("_edited")] if base.endswith("_edited") else base)
    return sorted(names)


def clean_list_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")
    return re.sub(r"_edited$", "", name)


def assign_quantities(df: pd.DataFrame, cards: list[dict], requested: dict[str, int]) -> pd.DataFrame:
    """Adds a Quantity column, matching Scryfall's names back to the requested ones."""
    wanted = {name.lower(): qty for name, qty in requested.items()}
    for name, qty in requested.items():
        wanted.setdefault(name.split(" // ")[0].lower(), qty)

    by_row_name = {}
    for card in cards:
        names = [card.get("name", "")] + [f.get("name", "") for f in card.get("card_faces") or []]
        names.append(card.get("name", "").split(" // ")[0])
        qty = next((wanted[n.lower()] for n in names if n.lower() in wanted), 1)
        for n in names:
            by_row_name.setdefault(n.lower(), qty)

    df["Quantity"] = [by_row_name.get(str(n).lower(), 1) for n in df["Name of the card"]]
    return df.drop_duplicates(subset="Name of the card", keep="first").reset_index(drop=True)


def carry_over_layouts(df: pd.DataFrame, list_name: str) -> tuple[pd.DataFrame, int]:
    """Reuses the finished layout of any card already marked Done in this or another list."""
    _, own_edited = list_paths(list_name)
    sources = [own_edited] + sorted(p for p in glob.glob("*_edited.csv") if p != own_edited)

    done = {}
    for path in sources:
        if not os.path.exists(path):
            continue
        prev = pd.read_csv(path, dtype=str).fillna("")
        if "processed_status" not in prev.columns:
            continue
        for _, r in prev[prev["processed_status"].str.strip().str.lower() == "done"].iterrows():
            done.setdefault(str(r["Name of the card"]).strip().lower(), r.to_dict())

    rows = []
    reused = 0
    for _, r in df.iterrows():
        prev = done.get(str(r["Name of the card"]).strip().lower())
        if prev:
            merged = dict(prev)
            merged["Quantity"] = r["Quantity"]
            rows.append(merged)
            reused += 1
        else:
            fresh = r.to_dict()
            fresh["processed_status"] = "Pending"
            rows.append(fresh)

    return pd.DataFrame(rows).fillna(""), reused


def import_list(text: str, list_name: str, log=print) -> dict:
    """Builds <list_name>.csv and <list_name>_edited.csv from a pasted decklist and/or CubeCobra links."""
    list_name = clean_list_name(list_name)
    if not list_name:
        raise ValueError("Give the list a name.")

    requested = parse_card_list(text, log=log)
    if not requested:
        raise ValueError("No cards found in that text.")
    log(f"Parsed {len(requested)} unique cards ({sum(requested.values())} total).")

    cards, not_found = fetch_scryfall_card_data(list(requested), log=log)
    if not cards:
        raise ValueError("None of those cards were found on Scryfall.")
    df = assign_quantities(process_cards(cards), cards, requested)

    raw_csv, edited_csv = list_paths(list_name)
    df.to_csv(raw_csv, index=False, encoding="utf-8-sig")
    edited, reused = carry_over_layouts(df, list_name)
    edited.to_csv(edited_csv, index=False, encoding="utf-8-sig")

    log(f"Saved {len(edited)} cards to '{edited_csv}' ({reused} already laid out from earlier lists).")
    if not_found:
        log("Not found on Scryfall: " + ", ".join(not_found))
    return {"list_name": list_name, "rows": len(edited), "reused": reused, "not_found": not_found}


def main():
    parser = argparse.ArgumentParser(
        description="Import a card list from a pasted decklist, a decklist file, or CubeCobra links."
    )
    parser.add_argument("name", help="Name for the list, e.g. 'mono_red'. Saved as <name>.csv / <name>_edited.csv")
    parser.add_argument(
        "sources", nargs="*",
        help="CubeCobra links and/or decklist text files. Leave out to paste a list, then press Ctrl-D.",
    )
    args = parser.parse_args()

    chunks = []
    for src in args.sources:
        if os.path.isfile(src):
            with open(src, encoding="utf-8") as f:
                chunks.append(f.read())
        else:
            chunks.append(src)
    if not chunks:
        print("Paste your decklist (or CubeCobra link), then press Ctrl-D on a new line:")
        chunks.append(sys.stdin.read())

    try:
        import_list("\n".join(chunks), args.name)
    except (ValueError, requests.RequestException) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
