import argparse
import math
import os
import pandas as pd
from PIL import Image, ImageDraw

from card_gen import get_safe_filename
from sheet_gen import DEFAULT_LIST, list_paths

PLAYTEST_DIR = "./playtest_cards"
PDF_DIR = "./pdf"
OUTPUT_PDF_PATTERN = "playtest_cube_print_slips_part{}.pdf"

PAGE_WIDTH = 2550
PAGE_HEIGHT = 3300

CARD_PRINT_WIDTH = 690
CARD_PRINT_HEIGHT = 990

LEFT_MARGIN = (PAGE_WIDTH - (3 * CARD_PRINT_WIDTH)) // 2   # 240 px
TOP_MARGIN = (PAGE_HEIGHT - (3 * CARD_PRINT_HEIGHT)) // 2   # 165 px

BASIC_LAND_COPIES = 30  # Adjust between 30 and 35 (default cube only; decklists carry their own basics)
NUM_PARTS = 3  # Default cube only; other lists go into a single PDF
BASIC_LANDS = ["Plains", "Island", "Swamp", "Mountain", "Forest"]
JPEG_QUALITY = 87  # Keeps each part ~40-45MB (cleanly below GitHub's 50MB warning and 100MB hard limit)


def draw_crop_marks(draw: ImageDraw.ImageDraw):
    col_coords = [
        LEFT_MARGIN,
        LEFT_MARGIN + CARD_PRINT_WIDTH,
        LEFT_MARGIN + (2 * CARD_PRINT_WIDTH),
        LEFT_MARGIN + (3 * CARD_PRINT_WIDTH),
    ]
    row_coords = [
        TOP_MARGIN,
        TOP_MARGIN + CARD_PRINT_HEIGHT,
        TOP_MARGIN + (2 * CARD_PRINT_HEIGHT),
        TOP_MARGIN + (3 * CARD_PRINT_HEIGHT),
    ]
    tick_length = 40
    line_color = (140, 140, 140)

    for x in col_coords:
        draw.line([(x, TOP_MARGIN - tick_length), (x, TOP_MARGIN - 10)], fill=line_color, width=2)
        draw.line([(x, TOP_MARGIN + (3 * CARD_PRINT_HEIGHT) + 10), (x, TOP_MARGIN + (3 * CARD_PRINT_HEIGHT) + tick_length)], fill=line_color, width=2)

    for y in row_coords:
        draw.line([(LEFT_MARGIN - tick_length, y), (LEFT_MARGIN - 10, y)], fill=line_color, width=2)
        draw.line([(LEFT_MARGIN + (3 * CARD_PRINT_WIDTH) + 10, y), (LEFT_MARGIN + (3 * CARD_PRINT_WIDTH) + tick_length, y)], fill=line_color, width=2)


def build_print_queue(list_name: str, basic_copies: int) -> list[str]:
    """Card PNG paths in list order, each repeated by its Quantity."""
    raw_csv, edited_csv = list_paths(list_name)
    csv_file = edited_csv if os.path.exists(edited_csv) else raw_csv
    df = pd.read_csv(csv_file, dtype=str).fillna("")

    queue, missing = [], []
    for _, row in df.iterrows():
        name = str(row.get("Name of the card", "")).strip()
        if not name or (basic_copies and name in BASIC_LANDS):
            continue
        path = os.path.join(PLAYTEST_DIR, f"{get_safe_filename(name)}.png")
        if not os.path.exists(path):
            missing.append(name)
            continue
        qty = str(row.get("Quantity", "")).strip()
        queue.extend([path] * (int(float(qty)) if qty else 1))

    # Land station: extra copies of each basic for the cube
    land_count = 0
    for land in BASIC_LANDS if basic_copies else []:
        path = os.path.join(PLAYTEST_DIR, f"{land}.png")
        if os.path.exists(path):
            queue.extend([path] * basic_copies)
            land_count += basic_copies

    if missing:
        print(f"Not rendered yet, left out ({len(missing)}): {', '.join(missing)}")
    print(f"Total cards to print: {len(queue)} ({len(queue) - land_count} list cards + {land_count} basic lands)")
    return queue


def create_print_pdf(list_name: str, basic_copies: int, num_parts: int, output_pattern: str):
    print_queue = build_print_queue(list_name, basic_copies)
    if not print_queue:
        print(f"No rendered cards found in '{PLAYTEST_DIR}' for '{list_name}'. Run card_gen.py --list {list_name} first.")
        return

    pages = []
    for i in range(0, len(print_queue), 9):
        chunk = print_queue[i : i + 9]
        page = Image.new("RGB", (PAGE_WIDTH, PAGE_HEIGHT), (255, 255, 255))
        draw = ImageDraw.Draw(page)

        for idx, card_path in enumerate(chunk):
            col = idx % 3
            row = idx // 3
            x = LEFT_MARGIN + (col * CARD_PRINT_WIDTH)
            y = TOP_MARGIN + (row * CARD_PRINT_HEIGHT)

            with Image.open(card_path) as card_img:
                resized = card_img.resize((CARD_PRINT_WIDTH, CARD_PRINT_HEIGHT), Image.Resampling.LANCZOS)
                page.paste(resized, (x, y))

        draw_crop_marks(draw)
        pages.append(page)

    if not pages:
        return

    os.makedirs(PDF_DIR, exist_ok=True)
    total_pages = len(pages)
    pages_per_part = math.ceil(total_pages / num_parts)

    print(f"Total pages: {total_pages}. Splitting into {num_parts} parts (~{pages_per_part} pages each)...\n")

    for part_idx in range(num_parts):
        start_p = part_idx * pages_per_part
        end_p = min(start_p + pages_per_part, total_pages)
        part_pages = pages[start_p:end_p]

        if not part_pages:
            continue

        out_path = os.path.join(PDF_DIR, output_pattern.format(part_idx + 1))
        print(f"Saving Part {part_idx + 1}/{num_parts} ({len(part_pages)} pages, sheets {start_p + 1}-{end_p}) to '{out_path}'...")
        part_pages[0].save(
            out_path,
            save_all=True,
            append_images=part_pages[1:],
            resolution=300.0,
            quality=JPEG_QUALITY,
        )
        file_size_mb = os.path.getsize(out_path) / (1024 * 1024)
        print(f"-> Created '{out_path}' ({file_size_mb:.1f} MB)")

    print(f"\nDone! All {num_parts} PDF files saved in '{PDF_DIR}/'.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Lay out a list's rendered cards 9 per page as print-ready PDFs")
    parser.add_argument("--list", default=DEFAULT_LIST, help=f"Card list to print (default: {DEFAULT_LIST})")
    parser.add_argument("--basics", type=int, default=None,
                        help=f"Extra copies of each basic land to add (default: {BASIC_LAND_COPIES} for the cube, 0 otherwise)")
    parser.add_argument("--parts", type=int, default=None,
                        help=f"Number of PDF files to split into (default: {NUM_PARTS} for the cube, 1 otherwise)")
    args = parser.parse_args()

    is_cube = args.list == DEFAULT_LIST
    basics = args.basics if args.basics is not None else (BASIC_LAND_COPIES if is_cube else 0)
    parts = args.parts if args.parts is not None else (NUM_PARTS if is_cube else 1)
    if is_cube:
        pattern = OUTPUT_PDF_PATTERN
    else:
        pattern = f"{args.list}_part{{}}.pdf" if parts > 1 else f"{args.list}.pdf"
    create_print_pdf(args.list, basics, parts, pattern)