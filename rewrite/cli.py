def run_server() -> bool:
    from rewrite.server import server
    from waitress import serve

    print("Starting LMDX server at http://localhost:5000")
    try:
        serve(server, host="localhost", port=5000)
    except Exception as e:
        print(f"Error starting LMDX server: {e}")
    return False

import os

def get_folder_size(folder: str) -> int:
    total_size = 0

    for dirpath, dirnames, filenames in os.walk(folder):
        for filename in filenames:
            filepath = os.path.join(dirpath, filename)

            if not os.path.islink(filepath):
                total_size += os.path.getsize(filepath)

    return total_size


def format_size(size: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024

    return f"{size:.2f} PB"



def db_optimize_images(max_workers=None):
    import sqlite3
    import os
    import tempfile
    from PIL import Image
    from tqdm import tqdm
    from concurrent.futures import ThreadPoolExecutor, as_completed

    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend", "database")
    db_path = os.path.join(data_dir, "database.db")
    cover_path = os.path.join(data_dir, "covers")
    pages_path = os.path.join(data_dir, "pages")

    if max_workers is None:
        max_workers = min(8, os.cpu_count() or 4)

    db = sqlite3.connect(db_path)
    cursor = db.cursor()


    def convert_image(directory, folder, file_name):
        old_path = os.path.join(directory, folder, file_name)

        if file_name.lower().endswith(".webp"):
            return {"status": "skipped"}

        new_name = os.path.splitext(file_name)[0] + ".webp"
        new_path = os.path.join(directory, folder, new_name)

        temp_fd, temp_path = tempfile.mkstemp(
            suffix=".webp.tmp",
            dir=os.path.dirname(old_path)
        )
        os.close(temp_fd)

        try:
            with Image.open(old_path) as image:
                image.save(temp_path, format="WEBP", compression=80)

            return {
                "status": "success",
                "old_path": old_path,
                "new_path": new_path,
                "temp_path": temp_path,
                "new_name": new_name,
                "new_size": os.path.getsize(temp_path),
            }

        except Exception:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise

    try:


        covers_before = get_folder_size(cover_path)
        pages_before = get_folder_size(pages_path)
        total_before = covers_before + pages_before

        print("\n--- Before optimization ---")
        print("Covers:", format_size(covers_before))
        print("Pages:", format_size(pages_before))
        print("Total:", format_size(total_before))

        cursor.execute(
            "SELECT muuid, size, file_name FROM cover_files"
        )
        covers = cursor.fetchall()

        cursor.execute(
            "SELECT cuuid, page_number, file_name FROM page_files"
        )
        pages = cursor.fetchall()

        jobs = []

        for muuid, size, file_name in covers:
            jobs.append((
                "cover",
                muuid,
                size,
                file_name,
                cover_path
            ))

        for cuuid, page_number, file_name in pages:
            jobs.append((
                "page",
                cuuid,
                page_number,
                file_name,
                pages_path
            ))

        print(f"\nImages to process: {len(jobs)}")
        print(f"Worker threads: {max_workers}")

        converted = {"cover": 0, "page": 0}
        errors = {"cover": 0, "page": 0}
        skipped = {"cover": 0, "page": 0}

        old_files_to_delete = []

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    convert_image,
                    directory,
                    folder,
                    file_name
                ): (table, folder, identifier, file_name)
                for table, folder, identifier, file_name, directory in jobs
            }

            for future in tqdm(
                as_completed(futures),
                total=len(futures),
                desc="Optimizing images"
            ):
                table, folder, identifier, file_name = futures[future]

                try:
                    result = future.result()

                    if result["status"] == "skipped":
                        skipped[table] += 1
                        continue

                    os.replace(
                        result["temp_path"],
                        result["new_path"]
                    )

                    if table == "cover":
                        cursor.execute(
                            """
                            UPDATE cover_files
                            SET file_name = ?
                            WHERE muuid = ? AND size = ?
                            """,
                            (
                                result["new_name"],
                                folder,
                                identifier
                            )
                        )
                    else:
                        cursor.execute(
                            """
                            UPDATE page_files
                            SET file_name = ?
                            WHERE cuuid = ?
                              AND page_number = ?
                            """,
                            (
                                result["new_name"],
                                folder,
                                identifier
                            )
                        )

                    if cursor.rowcount != 1:
                        raise RuntimeError(
                            f"Expected one updated {table} record, "
                            f"got {cursor.rowcount}"
                        )

                    old_files_to_delete.append(result["old_path"])
                    converted[table] += 1

                except Exception as e:
                    errors[table] += 1
                    print(
                        f"\nError processing {table} "
                        f"{folder}/{file_name}: {e}"
                    )

        db.commit()

        for old_path in old_files_to_delete:
            try:
                if os.path.exists(old_path):
                    os.remove(old_path)
            except OSError as e:
                print(f"\nCould not delete {old_path}: {e}")

        covers_after = get_folder_size(cover_path)
        pages_after = get_folder_size(pages_path)
        total_after = covers_after + pages_after

        print("\n--- After optimization ---")
        print("Covers:", format_size(covers_after))
        print("Pages:", format_size(pages_after))
        print("Total:", format_size(total_after))

        print("\n--- Space saved ---")
        print(
            "Covers:",
            format_size(covers_before - covers_after)
        )
        print(
            "Pages:",
            format_size(pages_before - pages_after)
        )
        print(
            "Total:",
            format_size(total_before - total_after)
        )

        if total_before:
            saved_percent = (
                (total_before - total_after) / total_before * 100
            )
            print(f"Space reduction: {saved_percent:.2f}%")

        print("\n--- Conversion results ---")

        for table in ("cover", "page"):
            print(
                f"{table.capitalize()}: "
                f"{converted[table]} converted, "
                f"{skipped[table]} skipped, "
                f"{errors[table]} errors"
            )

    finally:
        db.close()


def parse_input(data: str) -> bool:
    cmds = data.strip().lower().split()

    if not cmds:
        return False

    if cmds == ["database", "images", "optimize"]:
        print("Warning this optimization might make the quality a bit worse (convert all images to WEBP compression 80). proceed? [y/N]")
        if input(">").lower().strip() != "y":
            return False
        print("Optimizing database images...")
        db_optimize_images()
        return False

    elif cmds == ["run"]:
        return run_server()

    elif cmds == ["termidex"]:
        from rewrite.termidex import main as termidex_main
        termidex_main([])
        return False

    elif cmds in (["exit"], ["quit"]):
        print("Exiting LMDX CLI...")
        return True

    elif cmds == ["help"]:
        print("""
Available commands:
  database images optimize
  run
  termidex      terminal client (also: python -m rewrite.termidex)
  help
  exit
        """)
        return False

    else:
        print(f"Unknown command: {' '.join(cmds)}")
        return False


def main():
    print("LMDX CLI")
    print("Type 'help' to see available commands.")

    while True:
        try:
            data = input("> ")

            if parse_input(data):
                break

        except KeyboardInterrupt:
            print("\nExiting LMDX CLI...")
            break


if __name__ == "__main__":
    main()
