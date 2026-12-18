from opengsync_db import categories
import requests
import pandas as pd

from pydantic import SecretStr

class OpeNGSyncAPI:
    def __init__(self, base_url, api_token: SecretStr):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token

    def _headers(self) -> dict[str, str]:
        return {"X-API-Token": self.api_token.get_secret_value()}

    def _raise_for_status(self, response: requests.Response) -> None:
        try:
            response.raise_for_status()
        except requests.HTTPError as e:
            detail = response.text
            try:
                error = response.json()
            except ValueError:
                pass
            else:
                if isinstance(error, dict) and "detail" in error:
                    detail = str(error["detail"])
            raise requests.HTTPError(f"{response.status_code}: {detail}") from e

    def get_status(self):
        response = requests.get(f"{self.base_url}/api/status")
        return response
    
    def authenticate(self):
        response = requests.get(f"{self.base_url}/api/validate-api_token", headers=self._headers())
        self._raise_for_status(response)
        return response.json()
    
    def add_data_path(
        self,
        path: str,
        seq_request_id: int | None = None,
        project_id: int | None = None,
        experiment_id: int | None = None,
        library_id: int | None = None,
        path_type: categories.DataPathType | None = None,
    ):
        """Adds a data path associated with the given ids. Checks that path exists on server and is a child of a share-directory.

        Args:
            path (str): path to the data
            seq_request_id (int | None, optional): id of the sequencing request. Defaults to None.
            project_id (int | None, optional): id of the project. Defaults to None.
            experiment_id (int | None, optional): id of the experiment. Defaults to None.
            library_id (int | None, optional): id of the library. Defaults to None.
            path_type (categories.DataPathType | None): type of the data path (default: None -> infer based on filepath extension)
        Raises:
            ValueError: if none of seq_request_id, project_id, experiment_id, or library_id is provided
            requests.HTTPError: if the request fails

        Returns:
            dict: json response from the server
        """
        if seq_request_id is None and project_id is None and experiment_id is None and library_id is None:
            raise ValueError("At least one of seq_request_id, project_id, experiment_id, or library_id must be provided.")
        
        payload = {
            "project_id": project_id,
            "seq_request_id": seq_request_id,
            "experiment_id": experiment_id,
            "library_id": library_id,
            "path": path,
            "path_type_id": path_type.id if path_type is not None else None,
        }
        response = requests.post(f"{self.base_url}/api/shares/add-data_path", json=payload, headers=self._headers())
        self._raise_for_status(response)
        return response.json()
    
    def remove_data_paths(
        self,
        project_id: int | None = None,
        seq_request_id: int | None = None,
        experiment_id: int | None = None,
        library_id: int | None = None,
    ):
        """Removes all data paths associated with the given identifiers

        Args:
            project_id (int | None, optional): id of the project. Defaults to None.
            seq_request_id (int | None, optional): id of the sequencing request. Defaults to None.
            experiment_id (int | None, optional): id of the experiment. Defaults to None.
            library_id (int | None, optional): id of the library. Defaults to None.

        Raises:
            requests.HTTPError: if the request fails

        Returns:
            dict: json response from the server
        """
        payload = {
            "project_id": project_id,
            "seq_request_id": seq_request_id,
            "experiment_id": experiment_id,
            "library_id": library_id,
        }
        response = requests.delete(f"{self.base_url}/api/shares/remove-data_paths", json=payload, headers=self._headers())
        self._raise_for_status(response)
        return response.json()

    def query_barcode_sequence(self, sequence: str, limit: int = 5) -> pd.DataFrame:
        payload = {
            "sequence": sequence,
            "limit": limit
        }
        response = requests.post(f"{self.base_url}/api/barcodes/query-barcode-sequence", json=payload, headers=self._headers())
        self._raise_for_status(response)
        data = response.json()
        fc_results = pd.DataFrame(data["fc_results"])
        fc_results["orientation"] = "forward"
        rc_results = pd.DataFrame(data["rc_results"])
        rc_results["orientation"] = "rc"
        df = pd.concat([fc_results, rc_results], ignore_index=True).sort_values("hamming").reset_index(drop=True)
        df["type"] = df["type"].apply(lambda x: categories.BarcodeType.from_db(x["id"]))
        return df
    
    def set_library_lane_reads(self, library_id: int | None, experiment_name: str, lane: int, num_reads: int, qc: dict | None = None):
        """set the number of reads (and qc metadata) for a given library lane
        Experiment status -> DEMULTIPLEXED if all libraries in the experiment have their lane reads set

        Args:
            library_id (int | None): id of the library, or None for undetermined reads
            experiment_name (str): name of the experiment
            lane (int): lane number
            num_reads (int): number of reads
            qc (dict | None, optional): quality control information. Defaults to None.
        Returns:
            dict: json response from the server
        """
        payload = {
            "library_id": library_id,
            "experiment_name": experiment_name,
            "lane": lane,
            "num_reads": num_reads,
            "qc": qc
        }
        response = requests.post(f"{self.base_url}/api/stats/set-library-lane-reads", json=payload, headers=self._headers())
        self._raise_for_status(response)
        return response.json()

    def set_qc(self, library_id: int, qc: dict, sample_id: int | None = None):
        """Replaces the qc of a library, or of a sample-library link if sample_id is given.

        Args:
            library_id (int): id of the library
            qc (dict): quality control information (replaces existing qc)
            sample_id (int | None, optional): id of the sample. Defaults to None (library qc).

        Raises:
            requests.HTTPError: if the request fails

        Returns:
            dict: json response from the server
        """
        payload = {
            "library_id": library_id,
            "sample_id": sample_id,
            "qc": qc,
        }
        response = requests.post(f"{self.base_url}/api/stats/set-qc", json=payload, headers=self._headers())
        self._raise_for_status(response)
        return response.json()

    def add_library_qc(self, library_id: int, qc: dict):
        payload = {
            "library_id": library_id,
            "qc": qc,
        }
        response = requests.post(
            f"{self.base_url}/api/libraries/add-qc",
            json=payload,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        return response.json()

    def delete_library_qc(self, library_id: int, keys: list[str]):
        payload = {
            "library_id": library_id,
            "keys": keys,
        }
        response = requests.delete(
            f"{self.base_url}/api/libraries/delete-qc",
            json=payload,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        return response.json()

    def add_project_software(
        self,
        project_id: int,
        software: str,
        version: str,
        comment: str | None = None,
    ):
        payload = {
            "project_id": project_id,
            "software": software,
            "version": version,
            "comment": comment,
        }
        response = requests.post(
            f"{self.base_url}/api/projects/add-software",
            json=payload,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        return response.json()

    def delete_project_software(self, project_id: int, software: str):
        payload = {
            "project_id": project_id,
            "software": software,
        }
        response = requests.delete(
            f"{self.base_url}/api/projects/delete-software",
            json=payload,
            headers=self._headers(),
        )
        self._raise_for_status(response)
        return response.json()

    def get_project_data_paths(self, project_id: int) -> list[str]:
        response = requests.get(
            f"{self.base_url}/api/projects/{project_id}/data-paths",
            headers=self._headers(),
        )
        self._raise_for_status(response)
        return response.json()
    
    def release_project_data(
        self,
        project_id: int,
        internal_access: bool,
        time_valid_min: int,
        recipients: list[str] | None = None,
        anonymous_send: bool = False,
        mark_project_delivered: bool | None = None,
        comment: str | None = None,
        allow_unreadable: bool = False,
    ):
        """
        Creates temporary share-token and sends the token with instructions to recipients via email.
        Previous token is invalidated.
        Project status is updated to -> DELIVERED.
        Sequencing request share email links status -> DISPATCHED
        Library status -> SHARED

        Args:
            project_id (int): id of the project to share
            internal_access (bool): if True, add instructions for internal access
            time_valid_min (int): time in minutes for which the share is valid
            recipients (list[str] | None): list of email addresses to send the instructions to. If None, emails are sent to all emails added to Share-tab in the latest sequencing request.
            anonymous_send (bool, optional): if True, send the email anonymously. Defaults to False (owner of the API token).
            mark_project_delivered (bool | None, optional): if True, mark the project as delivered. If None, mark as delivered only if all libraries in the project are sequenced. Defaults to None.
            comment (str | None, optional): comment to include in the email. Defaults to None.
            allow_unreadable (bool, optional): release even if some of the shared paths (the data paths themselves, not their contents) cannot be read by the download service, so cannot be downloaded through the share link. Defaults to False: the release is refused and the error names them.
        Raises:
            requests.HTTPError: if the request fails

        Returns:
            dict: json response from the server
        """

        payload = {
            "project_id": project_id,
            "internal_access": internal_access,
            "time_valid_min": time_valid_min,
            "recipients": recipients,
            "anonymous_send": anonymous_send,
            "comment": comment,
            "allow_unreadable": allow_unreadable,
        }
        if mark_project_delivered is not None:
            payload["mark_project_delivered"] = mark_project_delivered
        response = requests.post(f"{self.base_url}/api/shares/release-project_data", json=payload, headers=self._headers())
        self._raise_for_status(response)
        return response.json()
    
    def __str__(self):
        return f"OpeNGSyncAPI('{self.base_url}')"

    def __repr__(self):
        return self.__str__()