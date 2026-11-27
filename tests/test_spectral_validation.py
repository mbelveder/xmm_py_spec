"""Regression checks for wrong neighbours and incomplete exposure sets."""

import shutil
import sys

from astropy.io import fits
import numpy as np
import pytest

from xmm_py_spec.core.validation import (
    SpectrumValidationError, validate_source_position,
    validate_spectral_products,
)
from xmm_py_spec import download_spectra as downloader


def make_exposure(directory, number='001', ra=163.58835):
    """Write one small, internally linked set of PPS spectral products."""
    directory.mkdir(parents=True, exist_ok=True)
    prefix = f'P0022740101PNS{number}'
    source = directory / f'{prefix}SRSPEC0008.FTZ'
    background = directory / f'{prefix}BGSPEC0008.FTZ'
    arf = directory / f'{prefix}SRCARF0008.FTZ'
    rmf = directory / f'pn_{number}.rmf'
    channels = np.arange(4)
    spec = fits.BinTableHDU.from_columns([
        fits.Column(name='CHANNEL', format='J', array=channels),
        fits.Column(name='COUNTS', format='J', array=[10, 20, 30, 40]),
    ], name='SPECTRUM')
    spec.header.update({
        'EXPOSURE': 1000., 'BACKSCAL': 1., 'AREASCAL': 1.,
        'SRC_RA': ra, 'SRC_DEC': 57.42895,
        'BACKFILE': background.name, 'ANCRFILE': arf.name,
        'RESPFILE': rmf.name,
        'SRCNUM': 8, 'INSTRUME': 'EPN',
    })
    primary = fits.PrimaryHDU()
    primary.header.update(OBS_ID='0022740101', EXPIDSTR=f'S{number}')
    fits.HDUList([primary, spec]).writeto(source)
    fits.HDUList([primary.copy(), spec.copy()]).writeto(background)
    response = fits.BinTableHDU.from_columns([
        fits.Column(name=name, format='E', array=np.ones(4))
        for name in ['ENERG_LO', 'ENERG_HI', 'SPECRESP']
    ], name='SPECRESP')
    response.header.update(INSTRUME='EPN', SRCNUM=8)
    fits.HDUList([fits.PrimaryHDU(), response]).writeto(arf)
    ebounds = fits.BinTableHDU.from_columns([
        fits.Column(name='CHANNEL', format='J', array=channels),
        fits.Column(name='E_MIN', format='E', array=np.arange(4)),
        fits.Column(name='E_MAX', format='E', array=np.arange(4) + 1),
    ], name='EBOUNDS')
    ebounds.header['INSTRUME'] = 'EPN'
    matrix = fits.BinTableHDU.from_columns([
        fits.Column(name='MATRIX', format='E', array=np.ones(4)),
    ], name='MATRIX')
    fits.HDUList([fits.PrimaryHDU(), matrix, ebounds]).writeto(rmf)
    return source, background, arf, rmf


def test_position_checks_second_exposure(tmp_path):
    make_exposure(tmp_path)
    make_exposure(tmp_path, '002', ra=163.60)
    with pytest.raises(SpectrumValidationError):
        validate_source_position(
            tmp_path, 'PN', 163.58835, 57.42895, tolerance_arcsec=5
        )


def test_products_are_matched_per_exposure(tmp_path):
    first = make_exposure(tmp_path)
    second = make_exposure(tmp_path, '002')
    assert not any(validate_spectral_products(tmp_path, 'PN').values())
    second[3].unlink()
    result = validate_spectral_products(tmp_path, 'PN')
    assert not result[first[0].name]
    assert 'RESPFILE' in result[second[0].name][0]
    assert not any(validate_spectral_products(
        tmp_path, 'PN', rmf_optional=True
    ).values())


def test_invalid_background_is_not_reused(tmp_path):
    source, background, _, _ = make_exposure(tmp_path)
    background.write_text('<html>not a spectrum</html>')
    assert 'BACKFILE' in validate_spectral_products(
        tmp_path, 'PN'
    )[source.name][0]


def test_source_with_nonfinite_position_is_rejected(tmp_path):
    source, _, _, _ = make_exposure(tmp_path)
    with fits.open(source, mode='update') as hdul:
        hdul['SPECTRUM'].header['SRC_RA'] = 'nan'
    with pytest.raises(SpectrumValidationError, match='nonfinite'):
        validate_source_position(tmp_path, 'PN', 163.58835, 57.42895)


def test_existing_pn_does_not_skip_missing_mos(tmp_path, mocker):
    root = tmp_path / '3002274010100001_229' / '0022740101_8'
    make_exposure(root / 'PPS' / 'PN')
    fetch = mocker.patch.object(
        downloader, 'download_xmm_data', side_effect=RuntimeError('offline')
    )
    result = downloader.download_observation(
        '3002274010100001', '0022740101', 8, str(tmp_path),
        obs_data={'srcid': '3002274010100001', 'obs_id': '0022740101',
                  'src_num': '8', 'user_srcid': '229',
                  'ra': 163.58835, 'dec': 57.42895},
        instruments=['PN', 'M1', 'M2'], pos_tol_arcsec=5,
    )
    assert result[0] == 'SKIPPED_VALID (PN)'
    assert [call.args[2] for call in fetch.call_args_list] == ['M1', 'M2']
    assert len(result) == 3


@pytest.mark.parametrize('flags, tolerance', [
    (['--position-tolerance', '5'], 5.), (['--no-position-check'], None),
])
def test_cli_forwards_position_options(mocker, flags, tolerance):
    mocker.patch.object(sys, 'argv', ['download_spectra', 'input.csv', *flags])
    mocker.patch.object(downloader, 'load_source_list', return_value=[{}])
    run = mocker.patch.object(downloader, 'download_spectra')
    downloader.main()
    assert run.call_args.kwargs['pos_tol_arcsec'] == tolerance


@pytest.mark.parametrize('obs_id, src_num', [
    ('0147511101', 8), ('0022740101', 1),
])
def test_cache_rejects_wrong_observation_or_source(tmp_path, obs_id, src_num):
    make_exposure(tmp_path)
    assert not downloader._existing_instrument_valid(
        tmp_path, 'PN', False, 163.58835, 57.42895, 5, obs_id, src_num
    )


@pytest.mark.parametrize('product, key, value', [
    (0, 'OBS_ID', '0147511101'),
    (0, 'EXPIDSTR', 'S099'),
    (0, 'SRCNUM', 1),
    (1, 'OBS_ID', '0147511101'),
    (1, 'EXPIDSTR', 'S099'),
    (1, 'SRCNUM', 1),
    (2, 'SRCNUM', 1),
    (2, 'INSTRUME', 'EMOS1'),
    (3, 'INSTRUME', 'EMOS1'),
])
def test_product_identity_is_checked(tmp_path, product, key, value):
    files = make_exposure(tmp_path)
    with fits.open(files[product], mode='update') as hdul:
        extension = {0: 'SPECTRUM', 1: 'SPECTRUM',
                     2: 'SPECRESP', 3: 'EBOUNDS'}[product]
        hdul[extension].header[key] = value
    assert not downloader._existing_instrument_valid(
        tmp_path, 'PN', False, 163.58835, 57.42895, 5, '0022740101', 8
    )


def test_linked_product_filename_must_match_exposure(tmp_path):
    first = make_exposure(tmp_path)
    second = make_exposure(tmp_path, '002')
    with fits.open(first[0], mode='update') as hdul:
        hdul['SPECTRUM'].header['BACKFILE'] = second[1].name
    assert not downloader._existing_instrument_valid(
        tmp_path, 'PN', False, 163.58835, 57.42895, 5, '0022740101', 8
    )


def test_optional_rmf_is_validated_when_present(tmp_path):
    _, _, _, rmf = make_exposure(tmp_path)
    rmf.write_bytes(b'broken response')
    assert not downloader._existing_instrument_valid(
        tmp_path, 'PN', True, 163.58835, 57.42895, 5, '0022740101', 8
    )
    rmf.unlink()
    assert downloader._existing_instrument_valid(
        tmp_path, 'PN', True, 163.58835, 57.42895, 5, '0022740101', 8
    )


def test_cache_replacement_preserves_stale_exposure_separately(tmp_path):
    output = tmp_path / 'obs'
    cached = output / 'PPS' / 'PN'
    stale = make_exposure(cached, '002', ra=100.)
    original = {p.name: p.read_bytes() for p in stale}
    fresh = tmp_path / 'stage'
    make_exposure(fresh)
    downloader._move_staged_files(fresh, output, 'PPS', 'PN')
    assert downloader._existing_instrument_valid(
        cached, 'PN', False, 163.58835, 57.42895, 5, '0022740101', 8
    )
    assert not (cached / stale[0].name).exists()
    for name, content in original.items():
        preserved = list((output / 'rejected').rglob(name))
        assert len(preserved) == 1
        assert preserved[0].read_bytes() == content


def test_copy_failure_preserves_original_cache(tmp_path, mocker):
    output = tmp_path / 'obs'
    cached = output / 'PPS' / 'PN'
    files = make_exposure(cached)
    original = {p.name: p.read_bytes() for p in files}
    fresh = tmp_path / 'stage'
    make_exposure(fresh, '002')
    mocker.patch.object(shutil, 'copytree', side_effect=OSError('disk full'))
    with pytest.raises(OSError, match='disk full'):
        downloader._move_staged_files(fresh, output, 'PPS', 'PN')
    assert {p.name: p.read_bytes() for p in cached.iterdir()} == original


def test_failed_promotion_restores_original_cache(tmp_path, mocker):
    output = tmp_path / 'obs'
    cached = output / 'PPS' / 'PN'
    files = make_exposure(cached)
    original = {p.name: p.read_bytes() for p in files}
    fresh = tmp_path / 'stage'
    make_exposure(fresh, '002')
    real_rename = type(cached).rename

    def fail_incoming(path, target):
        if path.name == 'incoming':
            raise OSError('promotion failed')
        return real_rename(path, target)

    mocker.patch.object(type(cached), 'rename', new=fail_incoming)
    with pytest.raises(OSError, match='promotion failed'):
        downloader._move_staged_files(fresh, output, 'PPS', 'PN')
    assert {p.name: p.read_bytes() for p in cached.iterdir()} == original
