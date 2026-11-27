"""
Core validation module for XMM-Newton spectral analysis.

This module provides centralized validation functionality including:
- Custom exceptions
- File and data validation
- Validation decorators
- Structured logging integration

Key features:
- Type-safe validation methods
- Consistent error handling
- Composable validation decorators
"""

from pathlib import Path
from typing import (Dict, List)
import logging
from ..utils import InstrumentType

# Configure module logger
logger = logging.getLogger(__name__)


class ValidationError(Exception):
    """Base exception for validation errors."""
    pass


class FileValidationError(ValidationError):
    """Exception raised for file validation failures."""
    pass


class DataValidationError(ValidationError):
    """Exception raised for data validation failures."""
    pass


class SpectrumValidationError(ValidationError):
    """Exception raised for spectrum-specific validation failures."""
    pass


def file_contains_html_error(path: Path, max_bytes: int = 2048) -> bool:
    """Return True if the file content looks like an HTML error page (e.g. 404).

    Used to detect when a download returned an HTTP error body that was
    saved into a file that should contain binary or RMF data.

    Args:
        path: Path to the file to check.
        max_bytes: Maximum number of bytes to read from the start of the file.

    Returns:
        True if the content appears to be HTML (e.g. DOCTYPE, <html>,
        error text).
        False if the file cannot be read or does not look like HTML.
    """
    if not path.is_file():
        return False
    try:
        with open(path, 'rb') as f:
            raw = f.read(max_bytes)
    except OSError:
        return False
    if not raw:
        return False
    text = raw.decode('utf-8', errors='replace')
    text_lower = text.lower()
    if '<!doctype' in text_lower or '<html' in text_lower:
        return True
    if 'not found' in text_lower or ('error' in text_lower and '<' in text):
        return True
    return False


def validate_downloaded_files(
    dir_path: Path,
    instrument: InstrumentType,
    rmf_optional: bool = False
) -> Dict[str, bool]:
    """Validate presence of required spectral files.

    Args:
        dir_path: Directory containing spectral files
        instrument: Instrument type to validate
        rmf_optional: If True, the RMF is not treated as a required file and is
            excluded from the result. Use when the canned-response host is
            unavailable so spectra/ARF still validate without the RMF.

    Returns:
        Dict mapping file types to validation status

    Raises:
        FileValidationError: If directory doesn't exist
    """
    if not dir_path.is_dir():
        raise FileValidationError(f"Invalid directory: {dir_path}")

    required_patterns = {
        'spectrum': f'*{instrument}*SRSPEC*.FTZ',
        'background': f'*{instrument}*BGSPEC*.FTZ',
        'arf': f'*{instrument}*ARF*.FTZ',
        'rmf': '*.rmf'
    }
    if rmf_optional:
        required_patterns.pop('rmf')

    result = {}
    for file_type, pattern in required_patterns.items():
        matches = list(dir_path.glob(pattern))
        if not matches:
            result[file_type] = False
            continue
        # RMF and ARF can be HTTP-fetched; treat HTML error content as missing
        if file_type in ('rmf', 'arf'):
            result[file_type] = not any(
                file_contains_html_error(p) for p in matches
            )
        else:
            result[file_type] = True
    return result


def validate_source_position(
    dir_path: Path,
    instrument: InstrumentType,
    ra: float,
    dec: float,
    tolerance_arcsec: float = 30.0,
) -> float:
    """Verify the extracted spectrum sits at the expected catalog position.

    Guards against the silent wrong-source failure caused by XSA reprocessing:
    nxsa selects a product purely by ``sourceno`` (our ``src_num``), but a
    reprocessing pass renumbers per-observation detections, so a stale
    ``src_num`` can resolve to a *different* physical source and be downloaded
    without any error. This compares the spectrum's ``SRC_RA``/``SRC_DEC``
    header against the catalog ``ra``/``dec`` and rejects mismatches.

    Args:
        dir_path: Directory containing the staged spectral files.
        instrument: Instrument type whose spectrum to check.
        ra: Catalog right ascension of the target source, in degrees.
        dec: Catalog declination of the target source, in degrees.
        tolerance_arcsec: Maximum allowed separation. Crowded fields also
            require neighbour and region checks; proximity alone does not
            establish source identity.

    Returns:
        The largest separation of any spectrum from the catalogue, in arcsec.

    Raises:
        SpectrumValidationError: If the spectrum is missing, lacks position
            keywords, or sits farther than ``tolerance_arcsec`` from the
            catalog position.
    """
    spec_files = list(dir_path.glob(f'*{instrument}*SRSPEC*.FTZ'))
    if not spec_files:
        raise SpectrumValidationError(
            f"No {instrument} spectrum found in {dir_path} for position check"
        )
    separations = [
        _spectrum_separation(p, ra, dec, tolerance_arcsec)
        for p in spec_files
    ]
    return max(separations)


def _spectrum_separation(spec_file, ra, dec, tolerance_arcsec):
    """Check one spectrum and return its separation in arcseconds."""
    from astropy.io import fits
    from astropy.coordinates import SkyCoord
    import astropy.units as u
    import math

    src_ra = src_dec = None
    with fits.open(spec_file) as hdul:
        for hdu in hdul:
            header = hdu.header
            if 'SRC_RA' in header and 'SRC_DEC' in header:
                src_ra = float(header['SRC_RA'])
                src_dec = float(header['SRC_DEC'])
                break
    if src_ra is None or src_dec is None:
        raise SpectrumValidationError(
            f"{spec_file.name} has no SRC_RA/SRC_DEC keywords; "
            f"cannot verify the extracted source position"
        )
    if not all(math.isfinite(x) for x in (src_ra, src_dec, ra, dec)):
        raise SpectrumValidationError(f'{spec_file.name}: nonfinite position')

    separation = (
        SkyCoord(src_ra, src_dec, unit=u.deg)
        .separation(SkyCoord(ra, dec, unit=u.deg))
        .arcsec
    )
    if separation > tolerance_arcsec:
        raise SpectrumValidationError(
            f"{spec_file.name} source is {separation:.1f}\" from the "
            f"catalog position (> {tolerance_arcsec:.0f}\" tolerance). The "
            f"src_num likely points at the wrong source after XSA "
            f"reprocessing renumbered detections."
        )
    return separation


def validate_spectral_products(
    dir_path, instrument, rmf_optional=False, obs_id=None, src_num=None
):
    """Validate the FITS products referenced by every source spectrum.

    Supply both obs_id and src_num to verify PPS filenames and FITS identity.
    An optional RMF may be absent, but any present RMF is still validated.

    Returns:
        Mapping from spectrum filename to a list of validation problems.
    """
    spectra = sorted(Path(dir_path).glob(f'*{instrument}*SRSPEC*.FTZ'))
    if not spectra:
        raise SpectrumValidationError(f'No {instrument} source spectra')
    result = {}
    extensions = {
        'BACKFILE': ('SPECTRUM', ('CHANNEL', 'COUNTS')),
        'ANCRFILE': ('SPECRESP', ('ENERG_LO', 'ENERG_HI', 'SPECRESP')),
        'RESPFILE': ('EBOUNDS', ('CHANNEL', 'E_MIN', 'E_MAX')),
    }
    for spectrum in spectra:
        problems = []
        try:
            header, channels = _check_product_table(
                spectrum, 'SPECTRUM', ('CHANNEL', 'COUNTS')
            )
            identity = _expected_pps_identity(
                spectrum, instrument, obs_id, src_num
            )
            if identity:
                _check_identity(header, identity, tuple(identity))
            for key, (extension, columns) in extensions.items():
                problem = _check_reference(
                    spectrum, header, channels, key, extension, columns,
                    identity, rmf_optional,
                )
                if problem:
                    problems.append(problem)
        except (OSError, KeyError, ValueError, TypeError) as error:
            problems.append(str(error))
        result[spectrum.name] = problems
    return result


def _expected_pps_identity(spectrum, instrument, obs_id, src_num):
    """Tie one PPS filename to the requested observation and detection."""
    import re

    if obs_id is None and src_num is None:
        return None
    if obs_id is None or src_num is None:
        raise ValueError('obs_id and src_num must be supplied together')
    pattern = (
        rf'P{obs_id}{instrument}([SU]\d{{3}})'
        rf'SRSPEC{int(src_num):04X}\.FTZ'
    )
    match = re.fullmatch(pattern, spectrum.name)
    if not match:
        raise ValueError(f'{spectrum.name}: unexpected PPS identity')
    return {
        'OBS_ID': str(obs_id), 'SRCNUM': int(src_num),
        'EXPIDSTR': match.group(1),
        'INSTRUME': {'PN': 'EPN', 'M1': 'EMOS1', 'M2': 'EMOS2'}[instrument],
    }


def _check_identity(header, expected, required=()):
    """Check available identity metadata; require keys present in this type."""
    for key in required:
        if key not in header:
            raise ValueError(f'missing identity keyword {key}')
    for key, value in expected.items():
        if key not in header:
            continue
        actual = header[key]
        actual = int(actual) if key == 'SRCNUM' else str(actual).strip()
        if actual != value:
            raise ValueError(f'{key} {actual!r} does not match {value!r}')


def _check_product_table(path, extension, columns):
    """Read and structurally validate a spectral FITS table."""
    from astropy.io import fits
    import numpy as np

    with fits.open(path) as hdul:
        hdul.verify('exception')
        table = hdul[extension]
        if not len(table.data) or not set(columns).issubset(table.data.names):
            raise ValueError(f'invalid {extension} table')
        if extension == 'SPECTRUM':
            for key in ('EXPOSURE', 'BACKSCAL', 'AREASCAL'):
                value = table.header.get(key, 1 if key == 'AREASCAL' else 0)
                if not np.isfinite(value) or value <= 0:
                    raise ValueError(f'invalid {key}: {value}')
        if extension == 'EBOUNDS':
            matrix = hdul['MATRIX']
            if not len(matrix.data) or 'MATRIX' not in matrix.data.names:
                raise ValueError('invalid MATRIX table')
        channels = (
            table.data['CHANNEL'].copy()
            if 'CHANNEL' in table.data.names else None
        )
        header = hdul[0].header.copy()
        header.update(table.header)
        return header, channels


def _check_reference(
    spectrum, header, channels, key, extension, columns,
    identity=None, rmf_optional=False,
):
    """Return a problem string for one missing or incompatible product."""
    import numpy as np

    reference = Path(str(header.get(key, '')).strip()).name
    optional = key == 'RESPFILE' and rmf_optional
    missing = reference.lower() in ('', 'none')
    path = spectrum.parent / reference
    if optional and (missing or not path.exists()):
        return None
    try:
        if missing:
            raise ValueError('missing reference')
        other_header, other_channels = _check_product_table(
            path, extension, columns
        )
        if identity:
            _check_link_identity(
                spectrum, reference, key, other_header, identity
            )
        if key == 'BACKFILE' and not np.array_equal(channels, other_channels):
            raise ValueError('background channels do not match source')
        if key == 'RESPFILE' and not np.isin(channels, other_channels).all():
            raise ValueError('RMF does not cover all source channels')
    except (OSError, KeyError, ValueError, TypeError) as error:
        return f'{key} {reference}: {error}'
    return None


def _check_link_identity(spectrum, reference, key, header, identity):
    """PPS backgrounds and ARFs belong to the same exposure as the source."""
    if key == 'RESPFILE':
        _check_identity(
            header, {'INSTRUME': identity['INSTRUME']}, ('INSTRUME',)
        )
        return
    product = {'BACKFILE': 'BGSPEC', 'ANCRFILE': 'SRCARF'}[key]
    if reference != spectrum.name.replace('SRSPEC', product):
        raise ValueError('linked PPS filename does not match source exposure')
    # ARFs store the source number and instrument in SPECRESP, but their
    # primary HDUs normally omit OBS_ID/EXPIDSTR. The filename supplies those.
    required = ('INSTRUME', 'SRCNUM')
    if key == 'BACKFILE':
        required += ('OBS_ID', 'EXPIDSTR')
    _check_identity(header, identity, required)


def validate_observation_table(obs_table: List[Dict]) -> None:
    """Validate observation table contents.

    Args:
        obs_table: List of observation dictionaries

    Raises:
        DataValidationError: If table is empty or missing required fields
    """
    if not obs_table:
        raise DataValidationError("Empty observation table provided")

    required_fields = {'obs_id', 'src_num', 'srcid'}
    if not all(field in obs_table[0] for field in required_fields):
        raise DataValidationError(f"Missing required fields: {required_fields}")


def validate_combine_args(args: List[str]) -> bool:
    """Validate spectral combination arguments.

    Args:
        args: List of combination arguments

    Returns:
        True if arguments are valid

    Raises:
        SpectrumValidationError: If required arguments are missing
    """
    required_params = {'pha=', 'bkg=', 'rmf=', 'arf='}
    missing = required_params - {
        param for param in required_params
        if any(arg.startswith(param) for arg in args)
    }

    if missing:
        raise SpectrumValidationError(
            f"Missing required spectral parameters: {missing}"
        )
    return True
