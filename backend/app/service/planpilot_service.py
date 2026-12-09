import os
import re
import time
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict
from ..persistence.models import FastDownwardRequest
from ..utils.parsing import (
    parse_facet_output,
    parse_solution_output,
    extract_plan_actions,
)
from ..utils.plan_utils import *
from fasb import wrappers_bindings as wb, interpreter_bindings as ib

class PlanpilotService:
    def __init__(self):
        self.nav = None
        self.route = []
        self.facets = []
        self.lock = threading.RLock()
        self.horizon = 0
        self.timeline = None

        self.last_sas_file_path = None
        self.last_hash_value = None
        self.last_encoding = None
        self.last_abs_steps = None


        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fasb")
        # ask the workerthread which thread it is (needed in _on_nav_thread)
        self.nav_thread = self.executor.submit(threading.current_thread).result()

    def run_planpilot_service(
        self, sas_file: str, horizon: int, encoding: str, abstract_time_steps: bool
    ) -> List[Dict]:
        print("Run planpilot")

        # Reset horizon and timeline
        self.horizon = 0
        self.timeline = None

        # Fetch SAS file from DB
        request_data = FastDownwardRequest.query.filter_by(
            sas_file_path=sas_file
        ).first()
        if not request_data:
            raise ValueError("SAS file not found in the database.")

        # Retrieve file details
        hash_value = request_data.hash_value
        sas_file_path = request_data.sas_file_path

        # Prepare LP file path
        current_directory = os.getcwd()
        lp_file_path = os.path.join(current_directory, "temp", hash_value, "output.lp")
        os.makedirs(os.path.dirname(lp_file_path), exist_ok=True)

        # Generate LP using plasp
        self._generate_lp_with_plasp(
            sas_or_pddl_path=sas_file_path,
            lp_output_path=lp_file_path,
            encoding_type=encoding,
            abstract_time_steps=abstract_time_steps,
            is_pddl_instance=False,
        )

        self._on_nav_thread(self._start_navigator, lp_file_path, horizon)

        self.horizon = horizon

        self.last_sas_file_path = sas_file_path
        self.last_hash_value = hash_value
        self.last_encoding = encoding
        self.last_abs_steps = abstract_time_steps
        return self.get_facets()

    def send_command(self, command: str, no_Output: bool = False) -> str:
        if not self.process:
            raise RuntimeError("FASB process not running")

        with self.lock:
            try:
                self.process.stdin.write(command + "\n")
                self.process.stdin.flush()

                if command.strip().startswith(("+", "-")):
                    print(command)
                    if no_Output:
                        return
                    return self.send_command("?")

                prev_len = len(self.output_buffer)
                timeout = 2.0
                last_change_time = time.time()
                current_len = prev_len

                while time.time() - last_change_time < timeout:
                    new_len = len(self.output_buffer)
                    if new_len > current_len:
                        current_len = new_len
                        last_change_time = time.time()
                    time.sleep(0.1)

                new_output = self.output_buffer[prev_len:]
                output_str = "".join(new_output)

                if command.startswith(("?", "#??", "#!!", "|= %", "|=")):
                    return parse_facet_output(output_str, command)

                if re.match(r"!\s*\d*$", command.strip()):
                    return parse_solution_output(output_str)

                return "\n".join(new_output)

            except BrokenPipeError:
                raise RuntimeError("FASB process closed the pipe unexpectedly.")
            except Exception as e:
                raise RuntimeError(
                    f"Unexpected error communicating with FASB or parsing output: {e}"
                )

    def get_facets(self, timestep=None) -> List[Dict]:
        facets = parse_facet_output(" ".join(self.facets), "?")
        if timestep is None:
            return facets
        ergebnis = []
        # get facets at a specific timestep
        for f in facets:
            if f["timestep"] == timestep:
                ergebnis.append(f)
        return ergebnis

    def _activate_facet(self, atom):
        # assigned only if fasb succeeds, so an error leaves the state unchanged
        self.facets, self.route = ib.activate_facets(self.nav, self.route, [atom])

    def activate_facet(self, facet_id, negative=False):
        atom = self._make_atom(facet_id, negative)
        self._on_nav_thread(self._activate_facet, atom)
        return self.get_facets()

    def _make_atom(self, facet_id, negative):
        if negative:
            atom = "~" + facet_id
        else:
            atom = facet_id
        return atom

    # deactivates a specific facet instead of undoing the last added facet
    def deactivate_facet(self, facet_id, negative=False):
        atom = self._make_atom(facet_id, negative)
        self._on_nav_thread(self._deactivate_facet, atom)
        return self.get_facets()

    def _deactivate_facet(self, atom):
        new_route = []
        for a in self.route:
            if a != atom:
                new_route.append(a)

        # assigned only if fasb succeeds, so an error leaves the state unchanged
        self.facets = ib.compute_facets(self.nav, new_route, [])
        self.route = new_route

    def count_facets(self):
        # fasb counts each facet as positive and negative
        return 2*len(self.facets) 
    
    def activate_best_plan(self, plan_file_path: str) -> Dict:
        # Resolve the request from DB
        request_data = FastDownwardRequest.query.filter_by(
            plan_file_path=plan_file_path
        ).first()
        if not request_data:
            raise ValueError("Plan file not found in the database.")

        hash_value = request_data.hash_value
        current_directory = os.getcwd()
        plan_file_path = os.path.join(current_directory, "temp", hash_value, "sas_plan")

        if not os.path.isfile(plan_file_path):
            raise FileNotFoundError("sas_plan file not found in expected location.")

        # Extract actions from plan
        parsed_facets = extract_plan_actions(plan_file_path)
        facets_by_timestep = {}
        for facet in parsed_facets:
            ts = facet["timestep"]
            facets_by_timestep[ts] = facet

        errors, timeline = [], []
        timeline = [{"timestep": t, "facets": []} for t in range(1, self.horizon + 1)]
        global_implied_ids = set()
        activated_plan_ids = set()

        errors.append(
            fetch_and_add_implied_facets(
                self, timeline, global_implied_ids, "plan", self.horizon
            )
        )

        for t in range(1, self.horizon + 1):
            step = timeline[t - 1]["facets"]

            plan_facet = facets_by_timestep.get(t)

            if plan_facet:
                errors.extend(fetch_and_add_optional_facets(self, timeline, t))

                facet_id = plan_facet["id"]
                if facet_id not in global_implied_ids:
                    plan_facet["selectionState"] = "+"
                    step.append({"type": "plan", "facets": [plan_facet]})

                    try:
                        cmd_str = "+ " + facet_id
                        self.send_command(cmd_str, no_Output=True)
                        activated_plan_ids.add(facet_id)
                    except Exception as e:
                        errors.append({"action": cmd_str, "error": str(e)})

                errors.append(
                    fetch_and_add_implied_facets(
                        self, timeline, global_implied_ids, facet_id, self.horizon
                    )
                )

            if not any(f["type"] in ("plan", "implied") for f in step):
                errors.extend(fetch_and_add_empty_facets(self, timeline, t))

            # If the step contains only implied facets, add them again as optional (since fast_update_plan does not update it anymore)
            elif all(f["type"] == "implied" for f in step):
                try:
                    # collect all implied facet entries into a single list
                    implied_facets = []
                    for implied_block in step:
                        implied_facets.extend(implied_block.get("facets", []))

                    if implied_facets:
                        # re-add them as optional facets directly
                        add_facet_to_timestep(timeline, t, "optional", implied_facets)
                    else:
                        errors.extend(fetch_and_add_empty_facets(self, timeline, t))
                except Exception as e:
                    errors.append(
                        {
                            "type": "readd-implied-as-optional",
                            "timestep": t,
                            "error": str(e),
                        }
                    )

        self.timeline = timeline

        facetCount = self.send_command("#?")

        return {
            "errors": errors,
            "bestPlan": parsed_facets,
            "timeline": timeline,
            "facetCount": facetCount,
        }

    def fast_update_plan_from_timestep(self, changed_timestep: int, commands) -> Dict:
        errors = []

        if not hasattr(self, "timeline") or not hasattr(self, "horizon"):
            raise RuntimeError("Timeline or horizon not initialized.")

        command = commands[0].strip()
        clean_id = command.lstrip("+-~ ").strip()
        t = changed_timestep

        # Apply user command
        fast_apply_user_command(self, command, t, errors)

        # Update timeline
        if not command.startswith("-"):
            # Fetch changes
            implied_facets = fetch_implied_facets(self, errors)
            removed_facets = fetch_removed_facets(self, errors)

            add_implied_facets(self, implied_facets, clean_id, errors)
            remove_facets_from_timeline(self, removed_facets, t, errors)

        # TODO: Launch background thread to calculate new timeline with changes

        # Get updated facet count
        facetCount = calculate_facet_count(self)

        # Return result
        return {
            "timeline": self.timeline,
            "errors": errors,
            "facetCount": facetCount,
        }

    def update_plan_from_timestep(self, changed_timestep: int, commands) -> Dict:
        errors = []

        if not hasattr(self, "timeline") or not hasattr(self, "horizon"):
            raise RuntimeError("Timeline or horizon not initialized in service.")

        saved_steps, global_implied_ids, activated_plan_ids, error_prepare = (
            prepare_timeline_for_update(self, changed_timestep)
        )
        errors.extend(error_prepare)

        command = commands[0]
        t = changed_timestep

        error_user_commands = apply_user_command(self, t, command, global_implied_ids)
        errors.append(error_user_commands)

        for step_data in saved_steps[1:]:
            t = step_data["timestep"]

            errors.extend(fetch_and_add_optional_facets(self, self.timeline, t))

            optionals = []
            for block in self.timeline[t - 1]["facets"]:
                if block.get("type") == "optional":
                    optionals = block.get("facets", [])
                    break

            optional_ids = {f.get("id") for f in optionals if "id" in f}

            # Use facets only from the current step_data
            facet_errors, reactivated_any = reactivate_facets_from_step(
                self, t, step_data, optional_ids, global_implied_ids
            )
            errors.extend(facet_errors)

            if not reactivated_any and optionals:
                current_step = self.timeline[t - 1]
                # Remove all facets with type 'optional'
                current_step["facets"] = [
                    f
                    for f in current_step.get("facets", [])
                    if f.get("type") != "optional"
                ]

                add_facet_to_timestep(self.timeline, t, "empty", optionals)

        # Finally update empty facets for all steps from changed timestep to horizon
        for t in range(changed_timestep, self.horizon + 1):
            used_ids = {
                f["id"]
                for block in self.timeline[t - 1]["facets"]
                for f in block.get("facets", [])
                if "id" in f
            }
            errors.extend(fetch_and_add_empty_facets(self, self.timeline, t, used_ids))

        facetCount = self.send_command("#?")

        return {
            "timeline": self.timeline,
            "errors": errors,
            "facetCount": facetCount,
        }

    def get_refreshed_timeline(self):
        errors, facet_count = refresh_optionals_and_empties(self)

        return {
            "timeline": self.timeline,
            "errors": errors,
            "facetCount": facet_count,
        }

    def get_refreshed_optional_facet(self, timestep_number: int):
        command = f"? {timestep_number}"  # query actions at this timestep
        try:
            facets = self.send_command(command)

            timeline_facet = {
                "type": "optional",
                "facets": facets,
                "causedBy": None,
            }

            return timeline_facet

        except Exception as e:
            print(
                f"Error refreshing optional facet for timestep {timestep_number}: {e}"
            )
            return None

    def refresh_timestep_optional_facet(self, timestep_number: int):
        # Refreshes the 'optional' facet for the given timestep and updates it in the timeline.
        refreshed_facet = self.get_refreshed_optional_facet(timestep_number)
        if refreshed_facet is None:
            print(f"Failed to refresh optional facet for timestep {timestep_number}")
            return None

        with self.lock:
            if self.timeline is None:
                print("Timeline not initialized — cannot update optional facet.")
                return None

            timestep_facets = self.timeline[timestep_number - 1]

            # Remove old optional facet from the list of facets
            timestep_facets["facets"] = [
                f for f in timestep_facets["facets"] if f.get("type") != "optional"
            ]

            # Add new optional facet
            timestep_facets["facets"].append(refreshed_facet)
            self.timeline[timestep_number - 1] = timestep_facets

            # Calculate facet count
            facet_count = calculate_facet_count(self)

            refreshed_answer = {
                "refreshedFacet": refreshed_facet,
                "facetCount": facet_count,
            }

        return refreshed_answer

    def restart_FASB(self):
        print("Starting FASB temp with cached parameters...")

        if (
            self.last_sas_file_path is None
            or self.last_hash_value is None
            or self.last_encoding is None
            or self.last_abs_steps is None
            or self.horizon is None
        ):
            raise RuntimeError("Cannot restart solver: missing cached metadata.")

        current_directory = os.getcwd()
        lp_file_path = os.path.join(
            current_directory, "temp", self.last_hash_value, "output.lp"
        )
        os.makedirs(os.path.dirname(lp_file_path), exist_ok=True)

        self._generate_lp_with_plasp(
            sas_or_pddl_path=self.last_sas_file_path,
            lp_output_path=lp_file_path,
            encoding_type=self.last_encoding,
            abstract_time_steps=self.last_abs_steps,
            is_pddl_instance=False,
        )

        self._start_navigator(lp_file_path, self.horizon)
        print("FASB restarted.")
        return self.nav

    def stop_fasb(self):

        self.nav = None
        self.route = []
        self.facets = []

    def _generate_lp_with_plasp(
        self,
        sas_or_pddl_path: str,
        lp_output_path: str,
        encoding_type: str = "exact",
        is_pddl_instance: bool = False,
        domain_file: str = None,
        abstract_time_steps: bool = False,
    ):
        current_directory = os.getcwd()
        plasp_binary = os.path.join(
            current_directory, "lib", "planpilot", "bin", "plasp"
        )

        encoding_dir = os.path.join(current_directory, "lib", "planpilot", "encodings")
        encoding_file = os.path.join(
            encoding_dir,
            (
                "exact-sequential-horizon.lp"
                if encoding_type == "exact"
                else "bounded-sequential-horizon.lp"
            ),
        )
        time_file = os.path.join(
            encoding_dir,
            (
                "abstract-time-steps.lp"
                if abstract_time_steps
                else "action-per-time-step.lp"
            ),
        )

        command = [plasp_binary, "translate"]
        if is_pddl_instance:
            if not domain_file:
                raise ValueError("Domain file is required for PDDL input.")
            command.extend([domain_file, sas_or_pddl_path])
        else:
            command.append(sas_or_pddl_path)

        with open(lp_output_path, "w") as lp_file:
            with open(encoding_file, "r") as ef:
                lp_file.write(ef.read())
            with open(time_file, "r") as tf:
                lp_file.write(tf.read())

            result = subprocess.run(
                command, stdout=lp_file, stderr=subprocess.PIPE, text=True
            )

        if result.returncode != 0:
            raise RuntimeError(f"plasp failed:\n{result.stderr}")

    def _start_navigator(self, lp_file_path: str, horizon: int) -> None:
        with open(lp_file_path, "r") as f:
            program = f.read()
        self.nav = wb.PyNavigator(program,["0", "-c", f"horizon={horizon}"])
        self.route = []
        self.facets = ib.compute_facets(self.nav, self.route, [])

    # run fn on the single worker thread that owns the PyNavigator (-> is unsendable)
    def _on_nav_thread(self, fn, *args, **kwargs):
        # already on the worker thread: run directly, otherwise deadlock
        if threading.current_thread() is self.nav_thread:
            return fn(*args, **kwargs)
        return self.executor.submit(fn, *args, **kwargs).result()

    